"""Tests for native Claude Code bridge helpers."""

from __future__ import annotations

import asyncio
import base64
import errno
import io
import itertools
import json
import logging
import os
import queue
import re
import shlex
import shutil
import socket
import subprocess
import sys
import tempfile
import textwrap
import threading
import time
import unicodedata
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext, suppress
from datetime import UTC, datetime
from http.client import BadStatusLine, RemoteDisconnected
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from itertools import pairwise
from pathlib import Path, PurePath, PurePosixPath, PureWindowsPath
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import httpx
import pytest

from omnigent.harnesses.claude_native import bridge as claude_native_bridge
from omnigent.harnesses.claude_native import hook as claude_native_hook
from omnigent.harnesses.claude_native.bridge import (
    _BACKGROUND_TASK_FIELD_MAX_CHARS,
    _LOGIN_GUIDANCE,
    _TURN_END_SCAN_BYTES,
    BackgroundAgentsAfterTurnReader,
    _claude_prompt_rendered,
    _escape_slash_command_text,
    _escape_unsupported_slash_command,
    _hook_record_from_jsonl_record,
    _is_box_rule,
    _JsonlRecord,
    _occupying_surface,
    apply_claude_launch_mcp_policy,
    augment_claude_args,
    claude_global_config_path,
    count_hook_events,
    display_cost_approval_popup,
    ensure_claude_workspace_trusted,
    inject_interrupt,
    inject_run_in_background,
    inject_user_message,
    is_auth_slash_command,
    kill_session,
    pane_closed_by_omnigent,
    pane_killed_by_omnigent,
    post_tools_changed,
    prepare_bridge_dir,
    program_status_turn_error,
    read_claude_session_id,
    read_hook_events_from_offset,
    read_launch_model,
    read_message_deltas_from_offset,
    read_permission_hook_config,
    read_seen_claude_session_ids,
    read_transcript_items_from_offset,
    read_transcript_items_since,
    read_transcript_path,
    record_hook_event,
    start_tool_relay,
    stop_hook_seen_since,
    write_tmux_target,
)
from omnigent.inner.native_attachments import materialize_attachment
from omnigent.native import native_cost_popup, policy_allow_cache
from omnigent.runtime.tool_call_deadline import cover_tool_call_deadline
from omnigent.util.reasoning_effort import CLAUDE_EFFORTS
from tests._helpers.live_server import terminate_process
from tests._helpers.native_bridge import isolated_subprocess_bridge_root, write_dead_owner_marker
from tests._helpers.stdio_jsonrpc import read_json_line, write_json_line
from tests.budgets import budget


@pytest.fixture(autouse=True)
def _trust_tmp_bridge_parent(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """
    Treat each test's temp dir as the Claude bridge root.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param tmp_path: Per-test temp directory.
    :returns: None.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path)


# The clear sent to a one-row input box: two Ctrl+K, then two Ctrl+U (CSI-u).
_CLEAR_ONE_ROW_COMPOSER = "\x1b[107;5u" * 2 + "\x1b[117;5u" * 2


def _composer_pane(draft: str = "") -> str:
    """
    Render a pane whose live input box holds *draft*.

    Claude Code always frames the composer with corner-free rules, and
    that frame is how the bridge tells the live input box apart from a
    prompt echoed into scrollback or an overlay's selected row, so a fake
    pane has to carry it to stand in for the real one.

    :param draft: Text sitting in the composer; empty means idle.
    :returns: The pane text.
    """
    return f"""\
──────────────────────────────
❯ {draft}
──────────────────────────────
  ? for shortcuts
"""


def _load_invocation_settings(args: list[str]) -> dict[str, Any]:
    settings_path = Path(args[args.index("--settings") + 1])
    return json.loads(settings_path.read_text(encoding="utf-8"))


# Hook commands run with a pinned PATH export whose directories may contain
# "python" in their names; interpreter checks apply to the command body.
_PATH_EXPORT_RE = re.compile(r"PATH=(?:'[^']*'|[^;])*; export PATH; ")


def _command_without_pinned_path(command: str) -> str:
    """The hook command with its ``PATH=...; export PATH;`` prefixes removed."""
    return _PATH_EXPORT_RE.sub("", command)


@pytest.fixture
def subprocess_bridge_root(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Yield a private bridge root that child interpreters trust through TMPDIR."""
    with isolated_subprocess_bridge_root(monkeypatch) as root:
        yield root


class _NoPrefixReadFile:
    """
    File wrapper that fails if a reader touches bytes before a cursor.

    :param handle: Wrapped file object returned by :class:`Path.open`.
    :param min_read_offset: Smallest byte offset that may be read.
    """

    def __init__(self, handle: Any, min_read_offset: int) -> None:
        """
        Initialize the tracking wrapper.

        :param handle: Wrapped file object returned by :class:`Path.open`.
        :param min_read_offset: Smallest byte offset that may be read.
        :returns: None.
        """
        self._handle = handle
        self._min_read_offset = min_read_offset

    def __enter__(self) -> _NoPrefixReadFile:
        """
        Enter the wrapped file context.

        :returns: This wrapper.
        """
        self._handle.__enter__()
        return self

    def __exit__(self, *args: object) -> object:
        """
        Exit the wrapped file context.

        :param args: Context-manager exception details.
        :returns: Wrapped ``__exit__`` return value.
        """
        return self._handle.__exit__(*args)

    def seek(self, *args: object) -> object:
        """
        Delegate a seek operation to the wrapped file.

        :param args: Seek arguments.
        :returns: Wrapped ``seek`` return value.
        """
        return self._handle.seek(*args)

    def tell(self) -> int:
        """
        Return the wrapped file's current offset.

        :returns: Current byte offset.
        """
        return int(self._handle.tell())

    def read(self, *args: object) -> object:
        """
        Read bytes after asserting the prefix is not touched.

        :param args: Read arguments.
        :returns: Wrapped ``read`` return value.
        """
        self._assert_not_prefix_read()
        return self._handle.read(*args)

    def readline(self, *args: object) -> object:
        """
        Read one line after asserting the prefix is not touched.

        :param args: Readline arguments.
        :returns: Wrapped ``readline`` return value.
        """
        self._assert_not_prefix_read()
        return self._handle.readline(*args)

    def _assert_not_prefix_read(self) -> None:
        """
        Raise if the wrapped file is positioned before the saved cursor.

        :returns: None.
        """
        if self.tell() < self._min_read_offset:
            raise AssertionError("byte-offset reader touched the JSONL prefix")


def _fail_if_path_reads_before_offset(
    monkeypatch: pytest.MonkeyPatch,
    path: Path,
    min_read_offset: int,
) -> None:
    """
    Patch :class:`Path.open` so reads before ``min_read_offset`` fail.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param path: Path whose reads should be tracked.
    :param min_read_offset: Smallest byte offset that may be read.
    :returns: None.
    """
    real_open = Path.open

    def _open_with_tracking(self: Path, *args: Any, **kwargs: Any) -> Any:
        """
        Wrap reads for the tracked path and delegate all other opens.

        :param self: Path being opened.
        :param args: Positional ``Path.open`` arguments.
        :param kwargs: Keyword ``Path.open`` arguments.
        :returns: File object or tracking wrapper.
        """
        handle = real_open(self, *args, **kwargs)
        if self == path:
            return _NoPrefixReadFile(handle, min_read_offset)
        return handle

    monkeypatch.setattr(Path, "open", _open_with_tracking)


def test_prepare_bridge_dir_preserves_token_and_updates_runtime(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Bridge setup is stable across wrapper re-runs for one session.

    If this regresses, reattaching ``omnigent claude`` can rotate the
    bearer token while the already-running MCP server still expects the
    old token.
    """
    root = tmp_path / "root"
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", root)

    first = prepare_bridge_dir(
        "conv_abc",
        workspace=tmp_path,
    )
    first_config = json.loads((first / "bridge.json").read_text(encoding="utf-8"))
    second = prepare_bridge_dir(
        "conv_abc",
        workspace=tmp_path / "later",
    )
    second_config = json.loads((second / "bridge.json").read_text(encoding="utf-8"))

    assert first == second
    assert second_config["token"] == first_config["token"]
    assert second_config["workspace"] == str(tmp_path / "later")
    assert "headers" not in second_config


def test_prepare_bridge_dir_preserves_permission_hook_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Re-preparing a bridge keeps the permission command hook's Omnigent URL.

    The claude-native ``PermissionRequest`` command hook reads
    ``permission_hook.json`` at hook time to learn which Omnigent server to
    POST to (the URL is not baked into Claude's launch args). A
    rebind/reattach that re-runs ``prepare_bridge_dir`` must NOT wipe
    that file — if it does, the permission subprocess bails with "AP
    server URL missing" and approval prompts silently stop reaching the
    web UI (a regression we guard against).
    """
    root = tmp_path / "root"
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", root)

    bridge_dir = prepare_bridge_dir("conv_abc", workspace=tmp_path)
    # ``augment_claude_args`` is the production path that writes
    # permission_hook.json (via ``build_hook_settings``) on cold launch.
    augment_claude_args(
        (),
        bridge_dir=bridge_dir,
        ap_server_url="http://127.0.0.1:8787",
        ap_auth_headers={"Authorization": "Bearer xyz"},
    )
    assert (bridge_dir / "permission_hook.json").exists()

    # Simulate a wrapper rebind/reattach that re-prepares the bridge
    # without relaunching the terminal (so build_hook_settings does not
    # run again to recreate the file).
    prepare_bridge_dir("conv_abc", workspace=tmp_path / "later")

    config = read_permission_hook_config(bridge_dir)
    assert config["ap_server_url"] == "http://127.0.0.1:8787"
    assert config["ap_auth_headers"] == {"Authorization": "Bearer xyz"}


def test_prepare_bridge_dir_restricts_filesystem_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Bridge directory and bearer token are not world-readable.

    `/tmp` is shared with other Unix users on the host. The bridge dir
    holds a bearer token the local MCP server uses; if its perms drift
    to a default 0o755 (dir) / 0o644 (file) other users on the box can
    read it and impersonate the runner against the MCP server. Per the
    design doc §12 the dir must be 0o700 and bearer files 0o600. A
    regression here would be invisible without an explicit stat assertion.
    """
    import stat

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "claude-native"
    )

    bridge_dir = prepare_bridge_dir("conv_abc", workspace=tmp_path)
    bridge_json = bridge_dir / "bridge.json"

    dir_mode = stat.S_IMODE(bridge_dir.stat().st_mode)
    bearer_mode = stat.S_IMODE(bridge_json.stat().st_mode)

    assert dir_mode == 0o700, (
        f"bridge dir at {bridge_dir} has mode {oct(dir_mode)}; "
        "expected 0o700 so other host users cannot enter it"
    )
    assert bearer_mode == 0o600, (
        f"bearer file {bridge_json} has mode {oct(bearer_mode)}; "
        "expected 0o600 so other host users cannot read the token"
    )


def test_prepare_bridge_dir_refuses_symlinked_ancestor(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Pre-created symlinked bridge ancestor is refused, not silently followed.

    Without `_ensure_secure_dir`, ``mkdir(parents=True, exist_ok=True)``
    happily walks through a symlinked intermediate dir, redirecting the
    bridge tree (including ``bridge.json``'s bearer token) to a path an
    attacker controls. A regression that removes the validation — or
    swaps it back to plain mkdir — would let this attack succeed.
    """
    # Layout: tmp_path is the trusted parent. Place a "claude-native"
    # symlink that points at a separate attacker-controlled directory
    # before any prepare_bridge_dir() call runs.
    attacker_dir = tmp_path / "attacker-controlled"
    attacker_dir.mkdir()
    symlink = tmp_path / "claude-native"
    symlink.symlink_to(attacker_dir, target_is_directory=True)

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", symlink)

    with pytest.raises(RuntimeError, match="symlink"):
        prepare_bridge_dir("conv_abc", workspace=tmp_path)

    # Confirm the bearer token did NOT land in the attacker-controlled
    # directory — the refusal happened before any file write.
    assert not (attacker_dir / "bridge.json").exists()


def test_serve_mcp_offers_only_relay_tools(tmp_path: Path) -> None:
    """
    The bridge serves no ``sys_os_*`` tools of its own.

    Claude's PreToolUse policy hook skips ``mcp__omnigent__*`` tools because
    the relay gates them, so a bridge-local ``sys_os_shell`` would run with no
    Omnigent policy check. Only the tools the relay advertises are listed or
    callable.
    """
    bridge_dir = prepare_bridge_dir("conv_relay_only", workspace=tmp_path)
    config = json.loads((bridge_dir / "bridge.json").read_text(encoding="utf-8"))
    assert "sandbox" not in config

    listed = claude_native_bridge._handle_mcp_request("tools/list", {}, bridge_dir)
    assert listed == {"tools": []}

    called = claude_native_bridge._handle_mcp_request(
        "tools/call",
        {"name": "sys_os_shell", "arguments": {"command": "id"}},
        bridge_dir,
    )
    assert called["isError"] is True
    assert json.loads(called["content"][0]["text"]) == {
        "error": (
            "Omnigent tools aren't available: this session's connection files are missing. "
            "If this doesn't clear within a few seconds, restart the session."
        )
    }


def test_ensure_secure_dir_succeeds_without_getuid(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Windows lacks ``os.getuid()``; bridge dir creation must still work."""
    monkeypatch.delattr(os, "getuid", raising=False)

    bridge_dir = tmp_path / "bridge-without-getuid"

    claude_native_bridge._ensure_secure_dir(bridge_dir)
    claude_native_bridge._ensure_secure_dir(bridge_dir)

    assert bridge_dir.is_dir()


def test_trusted_parent_accepts_qwen_native_bridge_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The relay's bridge-root allowlist accepts qwen-native bridge dirs.

    The comment relay (``start_tool_relay`` → ``_ensure_secure_dir`` →
    ``_trusted_parent_for_bridge_dir``) writes its JSON file under the
    harness's bridge dir, validating it lives below a known bridge root.
    qwen-native reuses this relay but keeps files under its own root
    (``$TMPDIR/omnigent-<uid>/qwen-native``); if that root is missing from the
    allowlist, every qwen-native session raises ``not under an allowed bridge
    root`` and the relay never starts (observed in a live runner log). This
    pins the qwen-native branch so the regression can't return.
    """
    from omnigent.harnesses.qwen_native import bridge as qwen_native_bridge

    # Distinct claude root so the qwen target can't match the claude branch
    # first (the autouse fixture points the claude root at ``tmp_path``).
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "claude-native"
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    # qwen root mirrors production shape: <uid-scoped temp>/qwen-native.
    qwen_root = tmp_path / "omnigent-test" / "qwen-native"
    monkeypatch.setattr(qwen_native_bridge, "_BRIDGE_ROOT", qwen_root)

    target = claude_native_bridge._absolute_syntactic_path(qwen_root / "abc123")
    trusted = claude_native_bridge._trusted_parent_for_bridge_dir(target)

    # Same anchor as cursor-native: the uid-scoped temp dir's parent.
    assert trusted == claude_native_bridge._absolute_syntactic_path(qwen_root.parent.parent)


def test_trusted_parent_accepts_kiro_native_bridge_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The relay's bridge-root allowlist accepts kiro-native bridge dirs.

    kiro-native reuses the shared ``serve-mcp`` / relay infrastructure but keeps
    files under its own root (``$TMPDIR/omnigent-<uid>/kiro-native``). Without the
    kiro branch, ``start_tool_relay`` -> ``_ensure_secure_dir`` ->
    ``_trusted_parent_for_bridge_dir`` raises ``not under an allowed bridge root``
    and the relay (and serve-mcp's own ``server.json`` write) never start. This
    pins the kiro-native branch.
    """
    from omnigent.harnesses.kiro_native import bridge as kiro_native_bridge

    # Distinct claude root so the kiro target can't match the claude branch
    # first (the autouse fixture points the claude root at ``tmp_path``).
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "claude-native"
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    # kiro root mirrors production shape: <uid-scoped temp>/kiro-native.
    kiro_root = tmp_path / "omnigent-test" / "kiro-native"
    monkeypatch.setattr(kiro_native_bridge, "_BRIDGE_ROOT", kiro_root)

    target = claude_native_bridge._absolute_syntactic_path(kiro_root / "abc123")
    trusted = claude_native_bridge._trusted_parent_for_bridge_dir(target)

    # Same anchor as cursor-native: the uid-scoped temp dir's parent.
    assert trusted == claude_native_bridge._absolute_syntactic_path(kiro_root.parent.parent)


def test_trusted_parent_accepts_devin_native_bridge_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The relay's bridge-root allowlist accepts devin-native bridge dirs.

    devin-native keeps its bridge files under its own uid-scoped temp root
    (``$TMPDIR/omnigent-<uid>/devin-native``), the same shape as cursor-native.
    Without the devin branch, the comment/tool relay's
    ``start_tool_relay`` -> ``_ensure_secure_dir`` ->
    ``_trusted_parent_for_bridge_dir`` raises ``not under an allowed bridge
    root`` and the relay never starts for devin sessions. This pins the
    devin-native branch.
    """
    from omnigent.harnesses.devin_native import bridge as devin_native_bridge

    # Distinct claude root so the devin target can't match the claude branch
    # first (the autouse fixture points the claude root at ``tmp_path``).
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "claude-native"
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    # devin root mirrors production shape: <uid-scoped temp>/devin-native.
    devin_root = tmp_path / "omnigent-test" / "devin-native"
    monkeypatch.setattr(devin_native_bridge, "_BRIDGE_ROOT", devin_root)

    target = claude_native_bridge._absolute_syntactic_path(devin_root / "abc123")
    trusted = claude_native_bridge._trusted_parent_for_bridge_dir(target)

    # Same anchor as cursor-native: the uid-scoped temp dir's parent.
    assert trusted == claude_native_bridge._absolute_syntactic_path(devin_root.parent.parent)


def test_trusted_parent_rejects_path_outside_all_roots_and_names_qwen(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A path under no known root is refused, and the error names the qwen root."""
    from omnigent.harnesses.qwen_native import bridge as qwen_native_bridge

    # Distinct claude root so ``outside`` below isn't swept under it (the autouse
    # fixture points the claude root at ``tmp_path``).
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "claude-native"
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    qwen_root = tmp_path / "omnigent-test" / "qwen-native"
    monkeypatch.setattr(qwen_native_bridge, "_BRIDGE_ROOT", qwen_root)

    outside = claude_native_bridge._absolute_syntactic_path(tmp_path / "somewhere-else" / "x")
    with pytest.raises(RuntimeError, match="not under an allowed bridge root") as exc:
        claude_native_bridge._trusted_parent_for_bridge_dir(outside)
    assert "qwen-native" in str(exc.value)


def test_record_hook_event_updates_transcript_state(tmp_path: Path) -> None:
    """
    Hook records expose Claude's JSONL transcript path to the executor.

    This fails if the harness would send channel messages but then have
    no transcript cursor to read Claude's response from.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"

    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "claude-session",
            "transcript_path": str(transcript_path),
        },
    )

    assert read_transcript_path(bridge_dir) == transcript_path
    assert count_hook_events(bridge_dir) == 1


def test_record_hook_event_ignores_foreign_identity(tmp_path: Path) -> None:
    """
    A side-channel event cannot re-aim the bridge at a foreign transcript.

    Ordinary mid-session events (tool edges, stops) carry whatever
    session_id/transcript_path their context reports; one from another
    session — e.g. a background Task agent's edge — used to silently
    repoint ``transcript_path``, starving the forwarder on a file that
    never grows. The event is still recorded; only identity is ignored.
    """
    bridge_dir = tmp_path / "bridge"
    pinned_transcript = tmp_path / "pinned.jsonl"
    foreign_transcript = tmp_path / "agent-foreign.jsonl"

    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "pinned-session",
            "transcript_path": str(pinned_transcript),
        },
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "Stop",
            "session_id": "foreign-session",
            "transcript_path": str(foreign_transcript),
        },
    )

    assert read_transcript_path(bridge_dir) == pinned_transcript
    assert read_claude_session_id(bridge_dir) == "pinned-session"
    assert read_seen_claude_session_ids(bridge_dir) == {"pinned-session"}
    # The event itself is still recorded — only its identity is ignored.
    assert count_hook_events(bridge_dir) == 2


@pytest.mark.parametrize("event_name", ["SessionStart", "Stop", "StopFailure"])
@pytest.mark.parametrize("marker", ["agent_id", "subagent_path"])
@pytest.mark.parametrize("parent_started", [False, True])
def test_record_hook_event_keeps_child_identity_out_of_parent_state(
    tmp_path: Path, event_name: str, marker: str, parent_started: bool
) -> None:
    bridge_dir = tmp_path / "bridge"
    parent_transcript = tmp_path / "parent.jsonl"
    if parent_started:
        record_hook_event(
            bridge_dir,
            {
                "hook_event_name": "SessionStart",
                "session_id": "parent",
                "transcript_path": str(parent_transcript),
            },
        )
    child: dict[str, Any] = {
        "hook_event_name": event_name,
        "session_id": "parent" if marker == "agent_id" else "child",
        "transcript_path": str(tmp_path / "subagents" / "agent-child.jsonl"),
    }
    if marker == "agent_id":
        child["agent_id"] = "child"
        child["transcript_path"] = str(tmp_path / "child.jsonl")
    record_hook_event(bridge_dir, child)

    assert read_transcript_path(bridge_dir) == (parent_transcript if parent_started else None)
    assert read_claude_session_id(bridge_dir) == ("parent" if parent_started else None)
    assert read_seen_claude_session_ids(bridge_dir) == ({"parent"} if parent_started else set())
    assert count_hook_events(bridge_dir) == 1 + int(parent_started)


@pytest.mark.parametrize("source", ["clear", "fork", "resume", "compact"])
def test_record_hook_event_session_start_rotates_identity(tmp_path: Path, source: str) -> None:
    """
    A SessionStart announcement legitimately moves the bridge's identity.

    /clear, /fork and resume all become a new Claude session announced by
    a SessionStart hook; the pin must follow the front door so rotation
    keeps working, and the prior id stays in the seen set for the
    fork-vs-resume classifier.
    """
    bridge_dir = tmp_path / "bridge"
    old_transcript = tmp_path / "old.jsonl"
    new_transcript = tmp_path / "new.jsonl"

    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "old-session",
            "transcript_path": str(old_transcript),
        },
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": source,
            "session_id": "new-session",
            "transcript_path": str(new_transcript),
        },
    )

    assert read_transcript_path(bridge_dir) == new_transcript
    assert read_claude_session_id(bridge_dir) == "new-session"
    assert read_seen_claude_session_ids(bridge_dir) == {"old-session", "new-session"}


def test_record_hook_event_teammate_start_keeps_main_transcript(tmp_path: Path) -> None:
    bridge_dir = tmp_path / "bridge"
    main_transcript = tmp_path / "main.jsonl"
    teammate_transcript = tmp_path / "teammate.jsonl"

    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "startup",
            "session_id": "main",
            "transcript_path": str(main_transcript),
        },
        tmux_pane="%1",
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "startup",
            "session_id": "teammate",
            "transcript_path": str(teammate_transcript),
        },
        tmux_pane="%2",
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "Stop",
            "session_id": "main",
            "transcript_path": str(main_transcript),
        },
    )

    assert read_transcript_path(bridge_dir) == main_transcript
    assert read_claude_session_id(bridge_dir) == "main"
    assert read_seen_claude_session_ids(bridge_dir) == {"main"}
    assert count_hook_events(bridge_dir) == 3


def test_record_hook_event_in_pane_restart_replaces_main_transcript(tmp_path: Path) -> None:
    bridge_dir = tmp_path / "bridge"
    old_transcript = tmp_path / "old.jsonl"
    replacement_transcript = tmp_path / "replacement.jsonl"

    claude_native_hook.record_hook_payload(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "startup",
            "session_id": "old",
            "transcript_path": str(old_transcript),
        },
        env={"TMUX_PANE": "%1"},
    )
    claude_native_hook.record_hook_payload(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "startup",
            "session_id": "replacement",
            "transcript_path": str(replacement_transcript),
        },
        env={"TMUX_PANE": "%1"},
    )
    claude_native_hook.record_hook_payload(
        bridge_dir,
        {
            "hook_event_name": "Stop",
            "session_id": "replacement",
            "transcript_path": str(replacement_transcript),
        },
        env={"TMUX_PANE": "%1"},
    )

    assert read_transcript_path(bridge_dir) == replacement_transcript
    assert read_claude_session_id(bridge_dir) == "replacement"
    assert read_seen_claude_session_ids(bridge_dir) == {"old", "replacement"}
    assert count_hook_events(bridge_dir) == 3


def test_record_hook_event_existing_pin_learns_pane_before_restart(tmp_path: Path) -> None:
    bridge_dir = tmp_path / "bridge"
    old_transcript = tmp_path / "old.jsonl"
    replacement_transcript = tmp_path / "replacement.jsonl"
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "startup",
            "session_id": "old",
            "transcript_path": str(old_transcript),
        },
    )
    record_hook_event(
        bridge_dir,
        {"hook_event_name": "Stop", "session_id": "old"},
        tmux_pane="%1",
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "source": "startup",
            "session_id": "replacement",
            "transcript_path": str(replacement_transcript),
        },
        tmux_pane="%1",
    )

    assert read_transcript_path(bridge_dir) == replacement_transcript
    assert read_claude_session_id(bridge_dir) == "replacement"


def test_record_hook_event_first_event_bootstraps_identity(tmp_path: Path) -> None:
    """
    With no pin yet, the first identity-bearing event is trusted.

    A fresh bridge may see an ordinary event before SessionStart lands
    (hook ordering is not guaranteed); refusing it would leave the
    forwarder with no transcript at all.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"

    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "UserPromptSubmit",
            "session_id": "claude-session",
            "transcript_path": str(transcript_path),
        },
    )

    assert read_transcript_path(bridge_dir) == transcript_path
    assert read_claude_session_id(bridge_dir) == "claude-session"


_STOP_HOOK_FEEDBACK = {
    "type": "user",
    "isMeta": True,
    "message": {"content": "Stop hook feedback:\nwait"},
}


def _write_turn(transcript_path: Path, *later_entries: dict[str, Any]) -> None:
    entries = [
        {"type": "user", "message": {"content": "go"}},
        {"type": "assistant", "message": {"content": [{"type": "text", "text": "done"}]}},
        *later_entries,
    ]
    transcript_path.write_text("".join(json.dumps(entry) + "\n" for entry in entries))


def _stop_leaving_agent_running(transcript_path: Path) -> dict[str, Any]:
    return {
        "hook_event_name": "Stop",
        "session_id": "claude-session",
        "transcript_path": str(transcript_path),
        "background_tasks": [{"id": "a1", "type": "subagent", "status": "running"}],
    }


def _append_entries(transcript_path: Path, *entries: dict[str, Any]) -> None:
    with transcript_path.open("a", encoding="utf-8") as transcript:
        for entry in entries:
            transcript.write(json.dumps(entry) + "\n")


@pytest.mark.parametrize(
    ("background_tasks", "agent_running"),
    [
        ([{"id": "a1", "type": "subagent", "status": "running"}], True),
        ([{"id": "a1", "type": "local_agent"}], True),
        ([{"id": "a1", "type": "agent", "status": "completed"}], False),
        ([{"id": "b1", "type": "local_bash", "status": "running"}], False),
        (None, False),
    ],
)
def test_record_hook_event_marks_a_stop_that_leaves_a_background_agent(
    tmp_path: Path, background_tasks: list[dict[str, str]] | None, agent_running: bool
) -> None:
    """Each main-session Stop records whether it left an unfinished background agent."""
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "transcript.jsonl"
    _write_turn(transcript_path, {"type": "system", "subtype": "stop_hook_summary"})
    record_hook_event(bridge_dir, _stop_leaving_agent_running(transcript_path))
    reader = BackgroundAgentsAfterTurnReader(bridge_dir)
    assert reader.read() is True
    stop: dict[str, Any] = {
        "hook_event_name": "Stop",
        "session_id": "claude-session",
        "transcript_path": str(transcript_path),
    }
    if background_tasks is not None:
        stop["background_tasks"] = background_tasks

    record_hook_event(bridge_dir, stop)

    assert reader.read() is agent_running


def test_background_agent_mark_names_only_the_running_agents(tmp_path: Path) -> None:
    """The hold keeps each running agent's display fields, not shells or finished agents."""
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "transcript.jsonl"
    _write_turn(transcript_path)
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "Stop",
            "session_id": "claude-session",
            "transcript_path": str(transcript_path),
            "background_tasks": [
                {"id": "a1", "type": "subagent", "status": "running", "description": "Audit"},
                {"id": "a2", "type": "agent", "status": "completed", "description": "Done"},
                {"id": "b1", "type": "local_bash", "status": "running", "command": "sleep 9"},
                {"id": "a3", "type": "local_agent", "description": "x" * 600, "extra": 1},
            ],
        },
    )
    reader = BackgroundAgentsAfterTurnReader(bridge_dir)

    assert reader.read() is True
    assert reader.agents == [
        {"id": "a1", "type": "subagent", "status": "running", "description": "Audit"},
        {"id": "a3", "type": "local_agent", "description": "x" * 512},
    ]

    record_hook_event(
        bridge_dir, {"hook_event_name": "UserPromptSubmit", "session_id": "claude-session"}
    )
    assert reader.read() is False
    assert reader.agents == []


@pytest.mark.parametrize("next_event", ["UserPromptSubmit", "StopFailure", "SessionStart"])
def test_record_hook_event_clears_the_background_agent_mark_on_the_next_turn(
    tmp_path: Path, next_event: str
) -> None:
    """Only the main session's next turn clears the mark; the agent's own hooks do not."""
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "transcript.jsonl"
    _write_turn(transcript_path)
    record_hook_event(bridge_dir, _stop_leaving_agent_running(transcript_path))
    reader = BackgroundAgentsAfterTurnReader(bridge_dir)
    for child_event in ("UserPromptSubmit", "Stop"):
        record_hook_event(
            bridge_dir,
            {"hook_event_name": child_event, "session_id": "claude-session", "agent_id": "a1"},
        )
    assert reader.read() is True

    record_hook_event(bridge_dir, {"hook_event_name": next_event, "session_id": "claude-session"})

    assert reader.read() is False


@pytest.mark.parametrize(
    ("appended_entries", "still_held"),
    [
        (
            [
                {"type": "attachment", "attachment": {"type": "hook_success"}},
                {"type": "system", "subtype": "stop_hook_summary"},
                {"type": "user", "isSidechain": True, "message": {"content": "agent step"}},
                {"type": {}},
                {"type": ["user"]},
            ],
            True,
        ),
        ([_STOP_HOOK_FEEDBACK], False),
        ([{"type": "assistant", "message": {"content": []}}], False),
    ],
)
def test_background_agent_mark_ends_when_the_main_conversation_continues(
    tmp_path: Path, appended_entries: list[dict[str, Any]], still_held: bool
) -> None:
    """A blocking Stop hook resumes the turn with no new prompt; its entries end the hold."""
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "transcript.jsonl"
    _write_turn(transcript_path)
    record_hook_event(bridge_dir, _stop_leaving_agent_running(transcript_path))
    reader = BackgroundAgentsAfterTurnReader(bridge_dir)
    assert reader.read() is True

    with transcript_path.open("a", encoding="utf-8") as transcript:
        transcript.write("not json\n")
    _append_entries(transcript_path, *appended_entries)

    assert reader.read() is still_held


def test_background_agent_mark_ignores_a_stop_another_hook_already_blocked(
    tmp_path: Path,
) -> None:
    """Claude may log a blocking hook's feedback before this hook records the Stop."""
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "transcript.jsonl"
    _write_turn(transcript_path, _STOP_HOOK_FEEDBACK, {"type": "attachment"})

    record_hook_event(bridge_dir, _stop_leaving_agent_running(transcript_path))

    assert BackgroundAgentsAfterTurnReader(bridge_dir).read() is False


@pytest.mark.parametrize(
    "transcript", ["missing_at_stop", "deleted_after_stop", "no_reply", "reply_beyond_scan"]
)
def test_background_agent_mark_needs_a_readable_turn_end(tmp_path: Path, transcript: str) -> None:
    """Without the turn's last reply in the transcript, a busy session stays running."""
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "transcript.jsonl"
    if transcript == "no_reply":
        transcript_path.write_text('{"type": "user", "message": {"content": "go"}}\n')
    elif transcript == "reply_beyond_scan":
        _write_turn(transcript_path, {"type": "attachment", "padding": "x" * _TURN_END_SCAN_BYTES})
    elif transcript == "deleted_after_stop":
        _write_turn(transcript_path)
    record_hook_event(bridge_dir, _stop_leaving_agent_running(transcript_path))
    reader = BackgroundAgentsAfterTurnReader(bridge_dir)
    if transcript == "deleted_after_stop":
        assert reader.read() is True
        transcript_path.unlink()

    assert reader.read() is False


def test_background_agent_mark_parses_each_complete_appended_line_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Polling through a long agent run parses only new lines, each once it is complete."""
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "transcript.jsonl"
    _write_turn(transcript_path)
    record_hook_event(bridge_dir, _stop_leaving_agent_running(transcript_path))
    parsed: list[bytes] = []
    entry_type = claude_native_bridge._main_conversation_entry_type
    monkeypatch.setattr(
        claude_native_bridge,
        "_main_conversation_entry_type",
        lambda line: parsed.append(line) or entry_type(line),
    )
    reader = BackgroundAgentsAfterTurnReader(bridge_dir)
    progress = json.dumps({"type": "progress", "data": {"type": "agent_progress"}})
    reply = json.dumps({"type": "assistant", "message": {"content": []}})

    with transcript_path.open("a", encoding="utf-8") as transcript:
        transcript.write(progress + "\n")
        transcript.flush()
        assert reader.read() is True
        assert reader.read() is True
        transcript.write(reply)
        transcript.flush()
        assert reader.read() is True
        transcript.write("\n")
        transcript.flush()
        assert reader.read() is False
        assert reader.read() is False

    assert parsed == [f"{progress}\n".encode(), f"{reply}\n".encode()]


@pytest.mark.parametrize("rewrite", ["replaced", "truncated", "cut_before_turn_end"])
def test_background_agent_mark_rescans_a_rewritten_transcript(
    tmp_path: Path, rewrite: str
) -> None:
    """A replaced or shortened transcript is rescanned; one without the turn's reply ends it."""
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "transcript.jsonl"
    _write_turn(transcript_path)
    record_hook_event(bridge_dir, _stop_leaving_agent_running(transcript_path))
    reader = BackgroundAgentsAfterTurnReader(bridge_dir)
    padding = {"type": "attachment", "padding": "x" * 1000}
    _append_entries(transcript_path, padding)
    assert reader.read() is True

    if rewrite == "replaced":
        replacement = tmp_path / "replacement.jsonl"
        _write_turn(replacement, _STOP_HOOK_FEEDBACK, padding)
        os.replace(replacement, transcript_path)
    elif rewrite == "truncated":
        _write_turn(transcript_path, _STOP_HOOK_FEEDBACK)
    else:
        transcript_path.write_text('{"type": "user", "message": {"content": "go"}}\n')

    assert reader.read() is False
    _append_entries(transcript_path, padding)
    assert reader.read() is False


_HOOK_COMMAND = "check-work-is-committed.sh"


def _record(entry_type: str, **fields: Any) -> dict[str, Any]:
    return {
        "type": entry_type,
        "uuid": str(uuid.uuid4()),
        # Claude stamps records when it writes them, at millisecond resolution.
        "timestamp": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "isSidechain": False,
        **fields,
    }


def _stop_hook_summary(*hook_errors: str) -> dict[str, Any]:
    return _record(
        "system",
        subtype="stop_hook_summary",
        hookCount=2,
        hookErrors=list(hook_errors),
        preventedContinuation=False,
        hasOutput=bool(hook_errors),
        stopReason="",
        level="suggestion",
    )


def _blocked_stop(
    reason: str = "Commit your work before finishing.", **fields: Any
) -> list[dict[str, Any]]:
    """What Claude Code writes when a Stop hook exits 2 with ``reason`` on stderr."""
    return [
        _record(
            "user",
            isMeta=True,
            message={
                "role": "user",
                "content": f"Stop hook feedback:\n[{_HOOK_COMMAND}]: {reason}\n",
            },
            **fields,
        ),
        _stop_hook_summary(f"[{_HOOK_COMMAND}]: {reason}\n"),
    ]


def test_a_stop_hook_feedback_prompt_is_not_mirrored_to_the_chat(tmp_path: Path) -> None:
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text("".join(json.dumps(record) + "\n" for record in _blocked_stop()))

    result = claude_native_bridge.read_transcript_items_from_offset(
        transcript, 0, start_line=0, agent_name="claude"
    )

    assert result.items == []
    assert result.stop_hook_feedback_at is not None


@pytest.mark.parametrize("updated_file", ["hook_identity", "model_vocabulary"])
def test_bridge_writers_preserve_concurrent_identity_and_model_updates(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, updated_file: str
) -> None:
    """A delayed writer must not replace another writer's newer bridge metadata."""
    bridge_dir = prepare_bridge_dir("conv_old", workspace=tmp_path)
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "native_old",
            "transcript_path": str(tmp_path / "old.jsonl"),
        },
    )
    claude_native_bridge.record_model_vocabulary(
        bridge_dir, launch_env=None, launch_model="model_old"
    )
    watched_path = bridge_dir / (
        "state.json" if updated_file == "hook_identity" else "bridge.json"
    )
    first_read = threading.Event()
    update_attempted = threading.Event()
    update_finished = threading.Event()
    writer_context = threading.local()
    original_read = claude_native_bridge._read_json_file

    def read_with_delayed_writer(path: Path) -> dict[str, Any]:
        result = original_read(path)
        if path == watched_path and getattr(writer_context, "delay", False):
            writer_context.delay = False
            first_read.set()
            assert update_attempted.wait(timeout=budget(3.0))
            # Expected to time out under correct locking: this bounded window only
            # lets a buggy unlocked write complete and clobber state (final asserts).
            update_finished.wait(timeout=0.5)
        return result

    monkeypatch.setattr(claude_native_bridge, "_read_json_file", read_with_delayed_writer)

    def delayed_write() -> None:
        writer_context.delay = True
        if updated_file == "hook_identity":
            record_hook_event(bridge_dir, {"hook_event_name": "Stop", "session_id": "native_old"})
        else:
            claude_native_bridge.write_active_session_id(bridge_dir, "conv_new")

    def newer_write() -> None:
        assert first_read.wait(timeout=budget(3.0))
        update_attempted.set()
        try:
            if updated_file == "hook_identity":
                record_hook_event(
                    bridge_dir,
                    {
                        "hook_event_name": "SessionStart",
                        "session_id": "native_new",
                        "transcript_path": str(tmp_path / "new.jsonl"),
                    },
                )
            else:
                claude_native_bridge.record_model_vocabulary(
                    bridge_dir, launch_env=None, launch_model="model_new"
                )
        finally:
            update_finished.set()

    with ThreadPoolExecutor(max_workers=2) as writers:
        delayed = writers.submit(delayed_write)
        newer = writers.submit(newer_write)
        delayed.result(timeout=budget(6.0))
        newer.result(timeout=budget(6.0))

    if updated_file == "hook_identity":
        assert read_claude_session_id(bridge_dir) == "native_new"
        assert read_transcript_path(bridge_dir) == tmp_path / "new.jsonl"
        assert read_seen_claude_session_ids(bridge_dir) == {"native_old", "native_new"}
        assert count_hook_events(bridge_dir) == 3
    else:
        assert claude_native_bridge.read_active_session_id(bridge_dir) == "conv_new"
        assert read_launch_model(bridge_dir) == "model_new"


def test_read_transcript_items_since_parses_claude_visible_events(tmp_path: Path) -> None:
    """
    Transcript parsing preserves user text, tools, results, and output.

    This covers the real Claude JSONL shapes observed in native CLI
    runs: user message strings, assistant ``tool_use`` blocks, user
    ``tool_result`` blocks, assistant text, and metadata records that
    must not become chat items.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps({"type": "permission-mode", "mode": "default"}),
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "user-1",
                        "message": {"role": "user", "content": "please inspect TODO.md"},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-tool-1",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {"type": "thinking", "thinking": "check the todo file first"},
                                {
                                    "type": "tool_use",
                                    "id": "toolu_read_1",
                                    "name": "Read",
                                    "input": {"file_path": "TODO.md"},
                                },
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "tool-result-1",
                        "parentUuid": "assistant-tool-1",
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "toolu_read_1",
                                    "content": "TODO contents",
                                    "is_error": False,
                                }
                            ],
                        },
                        "toolUseResult": {
                            "type": "text",
                            "file": {"filePath": "TODO.md", "content": "TODO contents"},
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "attachment",
                        "uuid": "metadata-attachment",
                        "attachment": {"type": "task_reminder", "content": [], "itemCount": 0},
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-text-1",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Done."}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cursor, current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert cursor == 6, "cursor should include metadata records even when they emit no items"
    assert [item.item_type for item in items] == [
        "message",
        "reasoning",
        "function_call",
        "function_call_output",
        "message",
    ]
    assert items[0].data == {
        "role": "user",
        "content": [{"type": "input_text", "text": "please inspect TODO.md"}],
    }
    reasoning = items[1]
    assert reasoning.data == {
        "agent": "claude-native-ui",
        "summary": [],
        "content": [{"type": "reasoning_text", "text": "check the todo file first"}],
    }
    tool_call = items[2]
    assert tool_call.data["name"] == "Read"
    assert json.loads(tool_call.data["arguments"]) == {"file_path": "TODO.md"}
    assert tool_call.data["call_id"] == "toolu_read_1"
    assert reasoning.response_id == tool_call.response_id
    assert items[3].response_id == tool_call.response_id
    assert items[3].data == {"call_id": "toolu_read_1", "output": "TODO contents"}
    assert items[4].response_id == tool_call.response_id
    assert items[4].data == {
        "role": "assistant",
        "agent": "claude-native-ui",
        "content": [{"type": "output_text", "text": "Done."}],
    }
    assert current_response_id == tool_call.response_id


def test_read_transcript_items_since_mirrors_thinking_as_reasoning(tmp_path: Path) -> None:
    """
    A ``thinking`` block becomes a ``reasoning`` item in the mirrored turn.

    Claude Code renders the thought in the TUI and persists it to the
    transcript, so the chat mirror must surface the same reasoning
    context: a ``reasoning`` item sharing the turn's response id,
    ordered before the answer text it precedes.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "assistant",
                "uuid": "assistant-1",
                "message": {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "thinking",
                            "thinking": "the user wants the token verbatim",
                            "signature": "sig",
                        },
                        {"type": "text", "text": "TOKEN"},
                    ],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert [item.item_type for item in items] == ["reasoning", "message"]
    reasoning, answer = items
    assert reasoning.data == {
        "agent": "claude-native-ui",
        "summary": [],
        "content": [{"type": "reasoning_text", "text": "the user wants the token verbatim"}],
    }
    assert reasoning.source_id.endswith(":0:reasoning"), (
        "reasoning items need a stable per-block source id so forwarder retries dedup"
    )
    assert reasoning.response_id == answer.response_id
    assert current_response_id == answer.response_id


def test_read_transcript_items_since_skips_unreadable_thinking(tmp_path: Path) -> None:
    """
    Thinking with no readable text mirrors nothing.

    A whitespace-only ``thinking`` block and a ``redacted_thinking``
    block (encrypted payload, no text anywhere — the TUI shows nothing
    either) must not produce a dead, empty reasoning section in chat.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "assistant",
                "uuid": "assistant-1",
                "message": {
                    "role": "assistant",
                    "content": [
                        {"type": "thinking", "thinking": "   "},
                        {"type": "redacted_thinking", "data": "opaque-bytes"},
                        {"type": "text", "text": "Done."},
                    ],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert [item.item_type for item in items] == ["message"]


def test_unwrap_pasted_content_markers_strips_claude_paste_wrappers() -> None:
    """
    Paste wrappers Claude adds to bracketed-paste input are removed for display.

    Omnigent injects every web-UI message as a bracketed paste, so Claude
    records even a short typed line wrapped in ``<pasted_content id=…>``
    markers. The mirrored user bubble must show the bare text.
    """
    unwrap = claude_native_bridge._unwrap_pasted_content_markers
    # A bare paste (the omnigent-delivered shape) becomes clean text.
    assert unwrap('\n\n<pasted_content id="a5f5">\nxyz\n</pasted_content id="a5f5">\n') == "xyz"
    # Interior newlines in the pasted body are preserved.
    assert (
        unwrap('\n\n<pasted_content id="x">\nline1\nline2\n</pasted_content id="x">\n')
        == "line1\nline2"
    )
    # Text the person typed with no paste is returned byte-for-byte.
    assert unwrap("just a normal message") == "just a normal message"
    assert unwrap("  keep leading/trailing spaces  ") == "  keep leading/trailing spaces  "
    # Text typed around a paste keeps the surrounding words, drops the tags.
    assert (
        unwrap('before\n\n<pasted_content id="x">\nmid\n</pasted_content id="x">\nafter')
        == "before\n\nmid\nafter"
    )
    # A closing tag that dropped the repeated id still unwraps.
    assert unwrap('\n\n<pasted_content id="x">\nabc\n</pasted_content>\n') == "abc"


def test_read_transcript_items_since_unwraps_pasted_content(tmp_path: Path) -> None:
    """
    A user message Claude wrapped as a paste mirrors to the UI as clean text.

    Reproduces the reported bug: a plainly typed ``xyz`` sent through the
    Omnigent web UI is delivered as a bracketed paste, so Claude persists it
    wrapped in ``<pasted_content id=…>`` markers. The forwarded user bubble
    must not carry the raw markers.
    """
    transcript_path = tmp_path / "session.jsonl"
    wrapped = '\n\n<pasted_content id="a5f5">\nxyz\n</pasted_content id="a5f5">\n'
    transcript_path.write_text(
        json.dumps(
            {"type": "user", "uuid": "user-1", "message": {"role": "user", "content": wrapped}}
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert [item.item_type for item in items] == ["message"]
    assert items[0].data == {
        "role": "user",
        "content": [{"type": "input_text", "text": "xyz"}],
    }


def test_read_transcript_items_since_unwraps_pasted_content_in_list_blocks(
    tmp_path: Path,
) -> None:
    """
    List-form user text blocks are unwrapped too.

    Claude ships user content as a string today, but the JSONL format is not
    under our control; the defensive list-form path must strip paste markers
    the same way so a format change can't regress the bug.
    """
    transcript_path = tmp_path / "session.jsonl"
    wrapped = '\n\n<pasted_content id="x">\nhello\n</pasted_content id="x">\n'
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "user-1",
                "message": {"role": "user", "content": [{"type": "text", "text": wrapped}]},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert items[0].data == {
        "role": "user",
        "content": [{"type": "input_text", "text": "hello"}],
    }


def test_read_transcript_items_since_strips_inline_image_data(tmp_path: Path) -> None:
    """
    Reading an image file must not replay its base64 data as prompt text.

    Claude's ``Read`` tool returns image files as a list of
    ``{"type": "image", "source": {"type": "base64", ...}}`` blocks.
    Serialized verbatim, a single image costs hundreds of thousands of
    tokens and overflows the context window on resume. The stored
    ``function_call_output`` must drop the base64 payload.
    """
    huge_b64 = "iVBORw0KGgo" + "A" * 100_000
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-tool-1",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "toolu_read_img",
                                    "name": "Read",
                                    "input": {"file_path": "chart.png"},
                                }
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "tool-result-1",
                        "parentUuid": "assistant-tool-1",
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "toolu_read_img",
                                    "content": [
                                        {
                                            "type": "image",
                                            "source": {
                                                "type": "base64",
                                                "media_type": "image/png",
                                                "data": huge_b64,
                                            },
                                        }
                                    ],
                                    "is_error": False,
                                }
                            ],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    outputs = [item for item in items if item.item_type == "function_call_output"]
    assert len(outputs) == 1
    output = outputs[0].data["output"]
    assert huge_b64 not in output, "base64 image data must not be replayed as text"
    # The placeholder names the media type and tells the agent how to
    # recover the image (re-run the tool call), so it is not silently lost.
    assert "image/png image omitted from history" in output
    assert "re-run the tool call" in output
    assert len(output) < 300


def test_read_transcript_items_since_marks_task_notifications_meta(tmp_path: Path) -> None:
    task_notification = (
        "<task-notification>\n"
        "<task-id>b1mhekpmy</task-id>\n"
        '<summary>Monitor event: "PR 2086 E2E UI + npm test CI results"</summary>\n'
        "<event>E2E UI Tests (shard 2/3)\tfail\t1m50s\thttps://example.test</event>\n"
        "</task-notification>"
    )
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "task-notification-1",
                "message": {"role": "user", "content": task_notification},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert current_response_id is None
    assert [item.item_type for item in items] == ["message"]
    assert items[0].data == {
        "role": "user",
        "is_meta": True,
        "content": [{"type": "input_text", "text": task_notification}],
    }


_TEAMMATE_MESSAGE = '<teammate-message teammate_id="reviewer">Done</teammate-message>'
_TASK_COMPLETION = (
    "<task-notification><task-id>agent-1</task-id><status>completed</status></task-notification>"
)
_BACKGROUND_TASK_REMINDER = (
    "<system-reminder>\n[SYSTEM NOTIFICATION - NOT USER INPUT]\n"
    "This is an automated background-task event, NOT a message from the user.\n\n"
    "<task-notification>\n<task-id>bx1</task-id>\n<status>completed</status>\n"
    '<summary>Background command "Run triage" completed (exit code 0)</summary>\n'
    "</task-notification>\n</system-reminder>"
)
_NESTED_RULES_REMINDER = (
    "<system-reminder>\nContents of /repo/.claude/rules/general.md:\n\n"
    "# Rules\nKeep changes focused.\n</system-reminder>"
)


def _read_native_user(
    tmp_path: Path,
    content: Any,
    *,
    queued: str | None = None,
    timestamp: str | None = None,
    **metadata: Any,
) -> tuple[int, str | None, list[Any]]:
    entry = (
        {
            "type": "attachment",
            "attachment": {
                "type": "queued_command",
                "commandMode": queued,
                "prompt": content,
                **metadata,
            },
        }
        if queued
        else {"type": "user", "message": {"role": "user", "content": content}, **metadata}
    )
    if timestamp is not None:
        entry["timestamp"] = timestamp
    transcript = tmp_path / "session.jsonl"
    transcript.write_text(_transcript_line(entry), encoding="utf-8")
    return read_transcript_items_since(
        transcript, 0, agent_name="Claude", current_response_id="active"
    )


@pytest.mark.parametrize("as_blocks", [False, True])
@pytest.mark.parametrize(
    "text,candidate",
    [
        (_TEAMMATE_MESSAGE, True),
        ('<agent-message from="reviewer">Done</agent-message>', True),
        (_TEAMMATE_MESSAGE + _TEAMMATE_MESSAGE, True),
        ("Another Claude session sent a message:\n" + _TEAMMATE_MESSAGE, True),
        ("A peer session sent a message while you were working:\n" + _TEAMMATE_MESSAGE, True),
        (
            "Another Claude session sent a message while you were working:\n" + _TEAMMATE_MESSAGE,
            True,
        ),
        (
            "Another Claude session sent a message:\n"
            + _TEAMMATE_MESSAGE
            + "\nThis came from another Claude session — not typed by your user, "
            "but working on their behalf.",
            True,
        ),
        ("Explain this: " + _TEAMMATE_MESSAGE, False),
        (_TEAMMATE_MESSAGE + "\nWhat does this mean?", False),
        ("```xml\n" + _TEAMMATE_MESSAGE + "\n```", False),
    ],
)
def test_team_markup_needs_provenance(
    tmp_path: Path, text: str, candidate: bool, as_blocks: bool
) -> None:
    content = [{"type": "text", "text": text}] if as_blocks else text
    _, _, items = _read_native_user(tmp_path, content)
    [item] = items
    assert item.agent_message_candidate is candidate
    assert item.data == {"role": "user", "content": [{"type": "input_text", "text": text}]}

    _, response_id, peers = _read_native_user(tmp_path, content, origin={"kind": "peer"})
    assert all(peer.data.get("is_meta") for peer in peers)
    assert response_id == "active"


@pytest.mark.parametrize(
    "queued,text,metadata",
    [
        ("prompt", _TEAMMATE_MESSAGE, {"isMeta": True}),
        ("prompt", _TEAMMATE_MESSAGE, {"origin": {"kind": "peer"}}),
        ("prompt", "<task-notification><task-id>task-1</task-id></task-notification>", {}),
        (
            None,
            "<task-notification><status>completed</status></task-notification>",
            {"isMeta": True},
        ),
        (
            None,
            "<task-notification><task-id>agent-1</task-id><status>completed</status>",
            {"isMeta": True},
        ),
        (None, _BACKGROUND_TASK_REMINDER, {}),
        (None, _NESTED_RULES_REMINDER + "\n" + _NESTED_RULES_REMINDER, {}),
        ("prompt", _BACKGROUND_TASK_REMINDER, {}),
    ],
)
def test_internal_scaffolding_does_not_split_parent_response(
    tmp_path: Path, queued: str | None, text: str, metadata: dict[str, Any]
) -> None:
    _, response_id, items = _read_native_user(tmp_path, text, queued=queued, **metadata)
    assert items == []
    assert response_id == "active"


@pytest.mark.parametrize(
    "content,origin,visible",
    [
        ([{"type": "text", "text": _NESTED_RULES_REMINDER}], None, []),
        (
            [
                {"type": "text", "text": _BACKGROUND_TASK_REMINDER},
                {"type": "text", "text": "Push the branch"},
            ],
            None,
            ["Push the branch"],
        ),
        (_NESTED_RULES_REMINDER, {"kind": "human"}, [_NESTED_RULES_REMINDER]),
        (
            [{"type": "text", "text": _NESTED_RULES_REMINDER}],
            {"kind": "human"},
            [_NESTED_RULES_REMINDER],
        ),
        (
            _NESTED_RULES_REMINDER + "\nWhat do these rules mean?",
            None,
            [_NESTED_RULES_REMINDER + "\nWhat do these rules mean?"],
        ),
    ],
)
def test_claude_system_reminders_stay_out_of_user_messages(
    tmp_path: Path, content: Any, origin: dict[str, str] | None, visible: list[str]
) -> None:
    _, response_id, items = _read_native_user(tmp_path, content, origin=origin)
    assert [block["text"] for item in items for block in item.data["content"]] == visible
    assert not any(item.data.get("is_meta") for item in items)
    assert response_id == (None if visible else "active")


@pytest.mark.parametrize("queued", [None, "prompt", "task-notification"])
@pytest.mark.parametrize("handback", [False, True])
def test_completion_preserves_hidden_provenance(
    tmp_path: Path, queued: str | None, handback: bool
) -> None:
    origin = {"kind": "peer", "handback": True, "senderTaskId": "agent-1"} if handback else None
    text = _TEAMMATE_MESSAGE if handback else _TASK_COMPLETION
    _, response_id, items = _read_native_user(
        tmp_path, text, queued=queued, isMeta=True, origin=origin
    )
    [item] = items
    assert item.data["is_meta"] is True
    assert item.subagent_return_id == ("agent-1" if handback else None)
    if queued or handback:
        assert response_id == "active"


@pytest.mark.parametrize("internal", [False, True])
def test_mixed_native_blocks_keep_human_text_and_hide_completion_guidance(
    tmp_path: Path, internal: bool
) -> None:
    text = "Internal guidance" if internal else "Explain the message format"
    content = [
        {"type": "text", "text": _TASK_COMPLETION if internal else _TEAMMATE_MESSAGE},
        {"type": "text", "text": text},
    ]
    _, _, items = _read_native_user(tmp_path, content, isMeta=internal)
    if internal:
        assert len(items) == 2
        assert all(item.data.get("is_meta") for item in items)
    else:
        [item] = items
        assert not item.agent_message_candidate
        assert [block["text"] for block in item.data["content"]] == [_TEAMMATE_MESSAGE, text]


@pytest.mark.parametrize("status", ["completed", "async_launched"])
def test_native_agent_tool_result_carries_only_completion_provenance(
    tmp_path: Path, status: str
) -> None:
    _, response_id, items = _read_native_user(
        tmp_path,
        [{"type": "tool_result", "tool_use_id": "tool-1", "content": "Result text"}],
        toolUseResult={"agentId": "agent-1", "status": status},
    )
    [item] = items
    assert item.subagent_return_id == ("agent-1" if status == "completed" else None)
    assert item.data == {"call_id": "tool-1", "output": "Result text"}
    assert response_id == "active"


def test_read_transcript_items_since_flags_compact_summary(tmp_path: Path) -> None:
    """
    An ``isCompactSummary`` user record is flagged, not rendered as a bubble.

    Claude writes an ``isCompactSummary: true`` user record carrying the
    continuation summary right after it compacts. The bridge must surface it
    as a single ``message`` item with ``is_compact_summary=True`` (so the
    forwarder can persist a durable compaction boundary) and preserve the
    summary text — never drop it or route it through slash/scaffolding
    detection.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "compact-summary-1",
                "isCompactSummary": True,
                "message": {
                    "role": "user",
                    "content": "This session is being continued. Prior summary: …",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert len(items) == 1
    assert items[0].is_compact_summary is True
    assert items[0].item_type == "message"
    assert items[0].data["content"][0]["text"].startswith("This session is being continued")


@pytest.mark.parametrize(
    "stdout",
    [
        "Not enough messages to compact.",
        "not enough messages to compact",
        "Nothing to compact.",
    ],
)
def test_read_transcript_items_since_flags_compact_noop(tmp_path: Path, stdout: str) -> None:
    """
    A ``/compact`` refusal stdout record is surfaced with its text.

    When Claude declines ``/compact`` (context too small), it writes the
    refusal to a standalone ``local_command`` stdout record — separate from
    the ``/compact`` command echo. The bridge must surface it as a
    ``slash_command`` item flagged ``is_compact_noop=True`` (so the forwarder
    dismisses the stranded "Compacting…" spinner) carrying the refusal text as
    ``output`` (so the web shows the same message Claude did).
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "compact-cmd",
                        "message": {
                            "role": "user",
                            "content": (
                                "<command-name>/compact</command-name>\n"
                                "            <command-message>compact</command-message>\n"
                                "            <command-args></command-args>"
                            ),
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "system",
                        "subtype": "local_command",
                        "uuid": "compact-stdout",
                        "isMeta": False,
                        "content": f"<local-command-stdout>{stdout}</local-command-stdout>",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    # Exactly one bubble: the bare ``/compact`` echo is deduped away so the
    # web shows a single "Command compact" row (like the terminal), and it
    # carries the refusal text as ``output``.
    compact_items = [item for item in items if item.data.get("name") == "compact"]
    assert len(compact_items) == 1, f"expected one /compact bubble, got {items!r}"
    noop = compact_items[0]
    assert noop.is_compact_noop is True
    assert noop.item_type == "slash_command"
    assert noop.data["kind"] == "command"
    assert noop.data["output"] == stdout.strip()

    byte_result = read_transcript_items_from_offset(
        transcript_path,
        0,
        start_line=0,
        agent_name="claude-native-ui",
    )
    record_items = [item for record in byte_result.record_items for item in record.items]
    assert record_items == byte_result.items


def test_read_transcript_items_since_keeps_real_bash_local_command(tmp_path: Path) -> None:
    """
    A non-refusal ``local_command`` stdout is not mistaken for a compact noop.

    A shell ``!cmd`` record still surfaces as a terminal command, never a
    flagged compact-noop item.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "system",
                "subtype": "local_command",
                "uuid": "bash-1",
                "content": ("<bash-input>echo hi</bash-input>\n<bash-stdout>hi</bash-stdout>"),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert all(not item.is_compact_noop for item in items), items


@pytest.mark.parametrize(
    "raw_text",
    [
        "Prompt is too long",
        "prompt is too long: 210000 tokens > 200000 maximum",
        "Prompt is too long\n",
    ],
)
def test_read_transcript_rewrites_prompt_too_long(tmp_path: Path, raw_text: str) -> None:
    """
    When Claude Code writes "Prompt is too long" to the transcript, the
    bridge rewrites it to actionable guidance so the web UI shows
    something useful instead of the raw API error.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "assistant",
                "uuid": "err-1",
                "message": {"role": "assistant", "content": raw_text},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _, _, items = read_transcript_items_since(transcript_path, 0, agent_name="claude-native-ui")

    assert len(items) == 1
    text = items[0].data["content"][0]["text"]
    assert "Context limit reached" in text
    assert "/compact" in text
    assert "/clear" in text


# The constant Claude Code writes when a response ends with stop_reason
# "max_tokens" (read out of @anthropic-ai/claude-code 2.1.268).
_RAW_OUTPUT_LIMIT_ERROR = (
    "API Error: Claude's response exceeded the 32000 output token maximum. "
    "To configure this behavior, set the CLAUDE_CODE_MAX_OUTPUT_TOKENS "
    "environment variable."
)
# The same record without the "API Error: " prefix, at a raised, comma-formatted
# limit and with a typographic apostrophe.
_RAW_OUTPUT_LIMIT_ERROR_VARIANT = (
    "Claude’s response exceeded the 64,000 output token maximum. To configure "
    "this behavior, set the CLAUDE_CODE_MAX_OUTPUT_TOKENS environment variable."
)


@pytest.mark.parametrize("raw_text", [_RAW_OUTPUT_LIMIT_ERROR, _RAW_OUTPUT_LIMIT_ERROR_VARIANT])
def test_read_transcript_rewrites_output_token_limit(tmp_path: Path, raw_text: str) -> None:
    """The CLI's flagged output-token-limit error becomes guidance the web user can act on."""
    text = _assistant_transcript_text(tmp_path, raw_text, is_api_error=True)

    assert text.startswith("Output limit reached")
    assert "shorter" in text
    assert "smaller pieces" in text
    assert "CLAUDE_CODE_MAX_OUTPUT_TOKENS" not in text
    assert "output token maximum" not in text


def test_read_transcript_leaves_unflagged_output_token_text_untouched(tmp_path: Path) -> None:
    """A model reply quoting the constant verbatim is unflagged, so it is forwarded as-is."""
    assert _assistant_transcript_text(tmp_path, _RAW_OUTPUT_LIMIT_ERROR) == _RAW_OUTPUT_LIMIT_ERROR


def _assistant_transcript_text(
    tmp_path: Path,
    raw_text: str,
    *,
    is_api_error: bool = False,
) -> str:
    """
    Return the display text the bridge produces for one assistant record.

    :param tmp_path: Directory to hold the throwaway transcript.
    :param raw_text: Assistant message content written to the JSONL.
    :param is_api_error: Write Claude Code's ``isApiErrorMessage`` flag
        beside ``message``, marking the record as CLI-authored.
    :returns: Text of the single parsed conversation item.
    """
    record: dict[str, Any] = {
        "type": "assistant",
        "uuid": "auth-1",
        "message": {"role": "assistant", "content": raw_text},
    }
    if is_api_error:
        record["isApiErrorMessage"] = True
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(record) + "\n",
        encoding="utf-8",
    )
    _, _, items = read_transcript_items_since(transcript_path, 0, agent_name="claude-native-ui")
    assert len(items) == 1
    return str(items[0].data["content"][0]["text"])


@pytest.mark.parametrize(
    "raw_text",
    [
        # Prose ABOUT the command — including a turn explaining this very
        # rewrite — must survive untouched.
        "You can run /login to sign in again.",
        "The CLI says: Please run /login\nBut the web chat cannot send it.",
        "Please run /clear",
        # Byte-identical to the CLI's error, but UNFLAGGED. Without the
        # flag there is nothing to tell it apart from a model quoting
        # the line, and replacing a real turn would delete an answer the
        # user asked for — so it is forwarded as-is.
        "Login expired · Please run /login",
    ],
)
def test_read_transcript_leaves_unflagged_login_text_untouched(
    tmp_path: Path,
    raw_text: str,
) -> None:
    """
    Only a CLI-flagged record gets the guidance, never an unflagged one.

    Appending remedy text to a real model answer that merely mentions
    ``/login`` would misdirect the user. ``isApiErrorMessage`` is the
    only evidence that the text is not model output; without it,
    nothing is touched.
    """
    assert _assistant_transcript_text(tmp_path, raw_text) == raw_text


def test_read_transcript_endpoint_zero_uses_endpoint_guidance(tmp_path: Path) -> None:
    raw_text = (
        "Please run /login · API Error: 403 Endpoint example-model has a rate limit set to 0."
    )
    rendered = _assistant_transcript_text(tmp_path, raw_text, is_api_error=True)

    assert rendered.startswith(raw_text + "\n\n")
    assert "endpoint is disabled" in rendered
    assert "rate limit is 0" in rendered
    assert "omni setup" not in rendered


def test_read_transcript_unflagged_endpoint_zero_prose_is_untouched(tmp_path: Path) -> None:
    raw_text = (
        "Please run /login · API Error: 403 Endpoint example-model has a rate limit set to 0."
    )
    assert _assistant_transcript_text(tmp_path, raw_text) == raw_text


@pytest.mark.parametrize(
    "raw_text",
    [
        # Verbatim constants from the claude binary (2.1.212). The last
        # two do NOT end in "Please run /login", so the unflagged
        # single-line anchor alone would miss them.
        "Login expired · Please run /login",
        "OAuth token revoked · Please run /login",
        "Please run /login · API Error: 401 Invalid Token",
        "Your organization has disabled API key authentication · Run /login "
        "to sign in with your claude.ai account",
    ],
)
def test_read_transcript_rewrites_flagged_api_error_anywhere(
    tmp_path: Path,
    raw_text: str,
) -> None:
    """
    A CLI-flagged record gets guidance appended wherever its ``/login`` sits.

    ``isApiErrorMessage`` is Claude Code's own marker for a record it
    synthesized instead of receiving from the model — an expired login
    never reaches the API, so there is no model turn behind the text.
    That makes a wider match safe, which is what catches the auth
    strings whose instruction sits mid-sentence. The CLI's own text is
    kept: variants whose remedy goes beyond re-auth must not lose it.
    """
    expected = f"{raw_text}\n\n{_LOGIN_GUIDANCE}"
    assert _assistant_transcript_text(tmp_path, raw_text, is_api_error=True) == expected


def test_read_transcript_flag_inside_message_also_counts(tmp_path: Path) -> None:
    """
    The flag is honoured inside ``message`` as well as beside it.

    Claude Code writes it as a sibling of ``message`` but reads it back
    from both places, so accept either rather than betting on one.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "assistant",
                "uuid": "auth-2",
                "message": {
                    "role": "assistant",
                    "content": "Credit balance too low · Run /login to switch accounts",
                    "isApiErrorMessage": True,
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _, _, items = read_transcript_items_since(transcript_path, 0, agent_name="claude-native-ui")

    rendered = items[0].data["content"][0]["text"]
    assert "omni setup" in rendered
    # The CLI's own diagnosis (a billing problem, not an expired login)
    # must survive: the guidance is appended, never a replacement.
    assert rendered.startswith("Credit balance too low · Run /login to switch accounts")


@pytest.mark.parametrize(
    "raw_text",
    [
        # Not about auth at all.
        "API Error: 500 Internal Server Error",
        # Auth errors that name /logout ALONE (verbatim from the binary).
        # Their remedy is unsetting an env var, which `omni setup` does
        # not do — appending its guidance there would only add noise.
        "ANTHROPIC_API_KEY is set · unset it or /logout to clear the saved key",
        "Unset the ANTHROPIC_API_KEY environment variable, or claude /logout then say continue",
        "This background session shares credentials with other sessions; /logout here has "
        "no effect. Run /logout from your main terminal to sign out.",
    ],
)
def test_read_transcript_flagged_record_without_login_is_untouched(
    tmp_path: Path,
    raw_text: str,
) -> None:
    """
    Flagging alone rewrites nothing — the text must name ``/login``.

    Two families must survive verbatim: API errors unrelated to auth
    (rate limits, overload, 5xx), and the auth errors that point at
    ``/logout`` alone. The latter describe an env var or a sibling
    session overriding the credential, and the instruction they carry —
    unset ``ANTHROPIC_API_KEY`` — is one ``omni setup`` cannot perform,
    so replacing the message would strand the user. A message naming
    both (``...then /logout and /login.``) still matches on ``/login``.
    """
    assert _assistant_transcript_text(tmp_path, raw_text, is_api_error=True) == raw_text


def test_read_transcript_rewrites_logout_and_login_together(tmp_path: Path) -> None:
    """
    A message naming BOTH commands is still a ``/login`` dead end.

    The CLI's "...then /logout and /login." shape ends in a re-auth
    instruction, so it takes the guidance via its ``/login`` — but its
    env-var prerequisite (unset or re-mint ``CLAUDE_CODE_OAUTH_TOKEN``,
    which ``omni setup`` cannot do) must stay on screen, so the CLI
    text is kept and the guidance appended below it.
    """
    raw_text = (
        "If CLAUDE_CODE_OAUTH_TOKEN is set, unset it or re-mint it for this "
        "account, then /logout and /login."
    )

    expected = f"{raw_text}\n\n{_LOGIN_GUIDANCE}"
    assert _assistant_transcript_text(tmp_path, raw_text, is_api_error=True) == expected


def test_read_transcript_login_guidance_in_managed_sandbox_points_at_a_new_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A managed sandbox (``IS_SANDBOX=1``) cannot run ``omni setup``.

    Its credentials arrive at launch, so the appended remedy names the only
    self-service step (a new session) and the fallback when that still fails
    (the sandbox administrator). The CLI's own text is kept.
    """
    monkeypatch.setenv("IS_SANDBOX", "1")
    raw_text = "Login expired · Please run /login"

    rendered = _assistant_transcript_text(tmp_path, raw_text, is_api_error=True)

    assert rendered.startswith(f"{raw_text}\n\n")
    assert "credentials at launch" in rendered
    assert "new session" in rendered
    assert "if sign-in still fails" in rendered
    assert "sandbox administrator" in rendered
    assert "refresh its credentials" in rendered
    assert "omni setup" not in rendered


def test_read_transcript_items_from_offset_skips_existing_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Byte-offset transcript reads do not reparse old JSONL prefixes.

    A poll after a large existing transcript should seek directly to
    the saved byte offset. The patched file wrapper raises if reads
    touch the old prefix, so this test fails under the prior full-file
    rescan behavior.
    """
    transcript_path = tmp_path / "session.jsonl"
    prefix = "".join(
        json.dumps(
            {
                "type": "user",
                "uuid": f"prefix-{index}",
                "message": {"role": "user", "content": f"prefix {index}"},
            }
        )
        + "\n"
        for index in range(100)
    )
    transcript_path.write_text(
        prefix
        + json.dumps(
            {
                "type": "assistant",
                "uuid": "assistant-new",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "new output"}],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )
    prefix_offset = len(prefix.encode("utf-8"))
    _fail_if_path_reads_before_offset(monkeypatch, transcript_path, prefix_offset)

    result = read_transcript_items_from_offset(
        transcript_path,
        prefix_offset,
        start_line=100,
        agent_name="claude-native-ui",
    )

    assert result.line_cursor == 101
    assert result.byte_offset == transcript_path.stat().st_size
    assert [item.item_type for item in result.items] == ["message"]
    assert result.items[0].data == {
        "role": "assistant",
        "agent": "claude-native-ui",
        "content": [{"type": "output_text", "text": "new output"}],
    }


def test_read_transcript_items_from_offset_warns_on_unmirrored_human_prompt(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A human-typed prompt that yields no user message is logged by shape.

    A human prompt the forwarder drops as CLI scaffolding leaves the web
    message it answers unsettled, so the server later reports it as never
    recorded. Plain prompts, real command echoes and a queued shell command
    (dropped on purpose) stay quiet, and the warning never carries the text.
    """
    records = [
        {
            "type": "user",
            "uuid": "lost",
            "origin": {"kind": "human"},
            "message": {
                "role": "user",
                "content": "<command-args>secret-output</command-args> what does this mean?",
            },
        },
        {
            "type": "user",
            "uuid": "plain",
            "origin": {"kind": "human"},
            "message": {"role": "user", "content": "fix the bug"},
        },
        {
            "type": "user",
            "uuid": "command",
            "origin": {"kind": "human"},
            "message": {"role": "user", "content": "<command-name>/model</command-name>"},
        },
        {
            "type": "attachment",
            "uuid": "queued-shell",
            "attachment": {
                "type": "queued_command",
                "origin": {"kind": "human"},
                "prompt": "pwd",
                "commandMode": "bash",
            },
        },
    ]
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
    )

    with caplog.at_level(logging.WARNING, logger="omnigent.harnesses.claude_native.bridge"):
        result = read_transcript_items_from_offset(
            transcript_path, 0, start_line=0, agent_name="claude-native-ui"
        )

    assert not [item for item in result.items if item.source_id.startswith("lost:")]
    warnings = [r.getMessage() for r in caplog.records if "human prompt record" in r.getMessage()]
    assert len(warnings) == 1
    assert "line=1 " in warnings[0]
    assert "has_command_markup=False" in warnings[0]
    assert "item_types=[]" in warnings[0]
    assert "secret-output" not in warnings[0]


def test_user_prompt_quoting_shell_markup_is_mirrored_as_a_message(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A pasted log that quotes ``<bash-*>`` markup is the person's prompt.

    Only a record that starts with the markup is a shell command. Parsing the
    quoted markup as a terminal command dropped the user message, so the web
    message it answered was later reported as never recorded.
    """
    pasted_logs = (
        '\n\n<pasted_content id="a1">\nwhy did this fail?\n'
        "<bash-input>make test</bash-input><bash-stdout>boom</bash-stdout>\n"
        '</pasted_content id="a1">\n'
    )
    records = [
        {
            "type": "user",
            "uuid": "prompt",
            "origin": {"kind": "human"},
            "message": {"role": "user", "content": pasted_logs},
        },
        {
            "type": "user",
            "uuid": "shell",
            "message": {"role": "user", "content": "<bash-input>pwd</bash-input>"},
        },
    ]
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "".join(json.dumps(record) + "\n" for record in records), encoding="utf-8"
    )

    with caplog.at_level(logging.WARNING, logger="omnigent.harnesses.claude_native.bridge"):
        result = read_transcript_items_from_offset(
            transcript_path, 0, start_line=0, agent_name="claude-native-ui"
        )

    by_record = {item.source_id.split(":")[0]: item for item in result.items}
    assert by_record["prompt"].item_type == "message"
    assert by_record["prompt"].data["role"] == "user"
    assert by_record["prompt"].data.get("is_meta") is not True
    assert by_record["prompt"].data["content"][0]["text"] == (
        "why did this fail?\n<bash-input>make test</bash-input><bash-stdout>boom</bash-stdout>"
    )
    assert by_record["shell"].item_type == "terminal_command"
    assert not [r for r in caplog.records if "human prompt record" in r.getMessage()]


def test_read_transcript_items_from_offset_preserves_partial_trailing_line(
    tmp_path: Path,
) -> None:
    """
    A partial trailing transcript JSON record is retried after completion.

    Claude writes JSONL append-only, and a poll can land after bytes
    are written but before the final newline. The reader must not
    advance the byte offset in that case or the completed record will
    be skipped forever.
    """
    transcript_path = tmp_path / "session.jsonl"
    partial = (
        '{"type":"assistant","uuid":"assistant-partial","message":{"role":"assistant",'
        '"content":[{"type":"text","text":"eventually complete"}]}'
    )
    transcript_path.write_text(partial, encoding="utf-8")

    first = read_transcript_items_from_offset(
        transcript_path,
        0,
        start_line=0,
        agent_name="claude-native-ui",
    )

    assert first.line_cursor == 0
    assert first.byte_offset == 0
    assert first.items == []

    with transcript_path.open("a", encoding="utf-8") as handle:
        handle.write("}\n")
    second = read_transcript_items_from_offset(
        transcript_path,
        first.byte_offset,
        start_line=first.line_cursor,
        agent_name="claude-native-ui",
    )

    assert second.line_cursor == 1
    assert second.byte_offset == transcript_path.stat().st_size
    assert [item.data for item in second.items] == [
        {
            "role": "assistant",
            "agent": "claude-native-ui",
            "content": [{"type": "output_text", "text": "eventually complete"}],
        }
    ]


def _transcript_line(entry: dict[str, Any]) -> str:
    """
    Serialize one transcript entry as a JSONL line.

    :param entry: Decoded transcript record.
    :returns: The record as a newline-terminated JSON string.
    """
    return json.dumps(entry) + "\n"


def _assistant_text_entry(uuid: str, text: str) -> dict[str, Any]:
    """
    Build a minimal assistant transcript entry.

    :param uuid: Record uuid (drives deterministic ids).
    :param text: Assistant output text.
    :returns: The decoded transcript record.
    """
    return {
        "type": "assistant",
        "uuid": uuid,
        "message": {"role": "assistant", "content": [{"type": "text", "text": text}]},
    }


def test_read_transcript_items_from_offset_stops_before_a_record_past_its_byte_limit(
    tmp_path: Path,
) -> None:
    """
    A byte limit counts from the read's offset and ends it before the record that would
    pass it, at a byte offset a later read resumes from.
    """
    lines = [_transcript_line(_assistant_text_entry(f"a{n}", f"text {n}")) for n in range(4)]
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("".join(lines), encoding="utf-8")
    start = len(lines[0])
    two_records = len(lines[1]) + len(lines[2])

    def read(byte_offset: int, byte_limit: int) -> claude_native_bridge.TranscriptReadResult:
        return read_transcript_items_from_offset(
            transcript_path,
            byte_offset,
            start_line=0,
            agent_name="claude-native-ui",
            byte_limit=byte_limit,
        )

    def records(result: claude_native_bridge.TranscriptReadResult) -> list[str]:
        return [item.source_id.partition(":")[0] for item in result.items]

    limited = read(start, two_records)
    assert records(limited) == ["a1", "a2"]
    assert limited.byte_limit_reached and limited.byte_offset == start + two_records
    assert records(read(start, two_records - 1)) == ["a1"]
    rest = read(limited.byte_offset, two_records)
    assert records(rest) == ["a3"] and not rest.byte_limit_reached


def test_scheduled_wake_opens_marked_turn(tmp_path: Path) -> None:
    """
    Assistant output inheriting a settled turn id opens a marked new turn.

    Cron and wakeup firings re-invoke Claude with no user transcript
    entry, so the resumed output would inherit the finished turn's id
    forever. With ``settled_response_id`` set to that id, the parser
    must mint a fresh id and prepend the scheduled-wake marker.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        _transcript_line(_assistant_text_entry("wake-1", "iteration two output"))
        + _transcript_line(_assistant_text_entry("wake-2", "more of iteration two")),
        encoding="utf-8",
    )

    result = read_transcript_items_from_offset(
        transcript_path,
        0,
        start_line=0,
        agent_name="claude-native-ui",
        current_response_id="resp_prev_turn",
        settled_response_id="resp_prev_turn",
    )

    kinds = [item.item_type for item in result.items]
    assert kinds == ["message", "message", "message"]
    marker = result.items[0]
    assert marker.data["role"] == "user"
    assert marker.data["content"] == [
        {"type": "input_text", "text": claude_native_bridge._SCHEDULED_WAKE_MARKER_TEXT}
    ]
    new_turn_id = marker.response_id
    assert new_turn_id != "resp_prev_turn"
    # The waking entry's output and the rest of the batch share the new id.
    assert [item.response_id for item in result.items] == [new_turn_id] * 3
    assert result.current_response_id == new_turn_id

    # Re-reads are idempotent: same window, same ids (retries dedupe on them).
    replay = read_transcript_items_from_offset(
        transcript_path,
        0,
        start_line=0,
        agent_name="claude-native-ui",
        current_response_id="resp_prev_turn",
        settled_response_id="resp_prev_turn",
    )
    assert [item.source_id for item in replay.items] == [item.source_id for item in result.items]
    assert [item.response_id for item in replay.items] == [
        item.response_id for item in result.items
    ]


@pytest.mark.parametrize("pending", [False, True])
def test_scheduled_wake_requires_settled_turn(tmp_path: Path, pending: bool) -> None:
    """
    Without a settle, post-turn assistant output inherits the active id.

    Mid-turn output (including a delta-held tail flushed late) must keep
    extending its own turn — no marker, no fresh id.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        _transcript_line(_assistant_text_entry("tail-1", "same turn tail")),
        encoding="utf-8",
    )

    result = read_transcript_items_from_offset(
        transcript_path,
        0,
        start_line=0,
        agent_name="claude-native-ui",
        current_response_id="resp_live_turn",
        pending_settled_response_id="resp_live_turn" if pending else None,
    )

    assert [item.item_type for item in result.items] == ["message"]
    assert result.items[0].data["role"] == "assistant"
    assert result.items[0].response_id == "resp_live_turn"
    assert result.current_response_id == "resp_live_turn"


@pytest.mark.parametrize("peer", [False, True])
@pytest.mark.parametrize("pending", [False, True])
@pytest.mark.parametrize("legacy_cursor", [False, True])
def test_scheduled_wake_not_marked_for_post_compaction_output(
    tmp_path: Path, peer: bool, pending: bool, legacy_cursor: bool
) -> None:
    """
    Post-compaction output in the SAME batch as the summary is no wake.

    The compaction card is the boundary; the resumed output continues
    the settled turn. A batch holding the ``isCompactSummary`` record
    AND the resumed assistant entry must parse the resume with the
    settle disarmed — no marker, same turn id.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        _transcript_line(
            {
                "type": "user",
                "uuid": "compact-1",
                "isCompactSummary": True,
                "timestamp": "1970-01-01T00:00:02Z",
                **({"origin": {"kind": "peer"}} if peer else {}),
                "message": {"role": "user", "content": "Summary of the prior context."},
            }
        )
        + (
            _transcript_line(
                {
                    "type": "user",
                    "origin": {"kind": "peer"},
                    "timestamp": "1970-01-01T00:00:02Z",
                    "message": {"role": "user", "content": _TEAMMATE_MESSAGE},
                }
            )
            if peer
            else ""
        )
        + _transcript_line(_assistant_text_entry("post-compact", "continuing the task")),
        encoding="utf-8",
    )

    reader = (
        claude_native_bridge.read_transcript_items_since_with_position
        if legacy_cursor
        else read_transcript_items_from_offset
    )
    result = reader(
        transcript_path,
        0,
        **({} if legacy_cursor else {"start_line": 0}),
        agent_name="claude-native-ui",
        current_response_id="resp_prev_turn",
        settled_response_id=None if pending else "resp_prev_turn",
        pending_settled_response_id="resp_prev_turn" if pending else None,
        pending_settled_at=1.0 if pending else None,
    )

    texts = [
        block.get("text")
        for item in result.items
        if item.item_type == "message"
        for block in item.data["content"]
        if isinstance(block, dict)
    ]
    assert claude_native_bridge._SCHEDULED_WAKE_MARKER_TEXT not in texts
    assert "[System: Message from another session]" not in texts
    if peer:
        assert result.items[-2].data["is_meta"] is True
    resumed = result.items[-1]
    assert resumed.data["role"] == "assistant"
    assert resumed.response_id == "resp_prev_turn"
    assert result.current_response_id == "resp_prev_turn"


def _read_peer_turn(
    transcript: Path,
    turn: str,
    prior: claude_native_bridge.TranscriptReadResult | None = None,
    *,
    stopped_at: float | None = 1.0,
) -> claude_native_bridge.TranscriptReadResult:
    """Read a peer turn from the start or the previous poll's cursor."""
    return read_transcript_items_from_offset(
        transcript,
        prior.byte_offset if prior else 0,
        start_line=prior.line_cursor if prior else 0,
        agent_name="Claude",
        current_response_id=prior.current_response_id if prior else "active",
        settled_response_id="active" if turn == "settled" else None,
        pending_settled_response_id="active" if turn == "pending" else None,
        pending_settled_at=stopped_at if turn == "pending" else None,
    )


@pytest.mark.parametrize("shape", ["string", "blocks", "queued"])
@pytest.mark.parametrize("provenance", ["peer", "handback", "meta-envelope"])
@pytest.mark.parametrize("turn", ["settled", "pending"])
def test_peer_message_wake_label_across_batches(
    tmp_path: Path, shape: str, provenance: str, turn: str
) -> None:
    """Peer labels preserve provenance and response identity across split polls and replay."""
    metadata: dict[str, Any] = {"origin": {"kind": "peer"}}
    if provenance == "meta-envelope":
        metadata = {"isMeta": True}
    elif provenance == "handback":
        metadata.update(
            isMeta=True, origin={"kind": "peer", "handback": True, "senderTaskId": "agent-1"}
        )
    text = _TEAMMATE_MESSAGE if provenance == "meta-envelope" else "The other session finished."
    content = [{"type": "text", "text": text}] if shape == "blocks" else text
    _read_native_user(
        tmp_path,
        content,
        queued="prompt" if shape == "queued" else None,
        timestamp="1970-01-01T00:00:02Z",
        **metadata,
    )
    transcript = tmp_path / "session.jsonl"
    original = _read_peer_turn(transcript, "active")
    assert original.current_response_id == "active"
    first = _read_peer_turn(transcript, turn)
    marker, *hidden = first.items
    assert marker.data["content"][0]["text"] == "[System: Message from another session]"
    assert marker.data["is_meta"] is True
    assert marker.response_id == first.current_response_id != "active"
    assert hidden == original.items
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(_transcript_line(_assistant_text_entry("peer-reply", "Continuing.")))
    tail = _read_peer_turn(transcript, turn, first)
    whole = _read_peer_turn(transcript, turn)
    assert [*first.items, *tail.items] == whole.items == _read_peer_turn(transcript, turn).items
    assert len(tail.items) == 1
    assert tail.items[0].data["content"] == [{"type": "output_text", "text": "Continuing."}]
    assert tail.items[0].response_id == tail.current_response_id
    assert tail.current_response_id == first.current_response_id == whole.current_response_id


@pytest.mark.parametrize(
    "timestamp,stopped_at",
    [
        ("1970-01-01T00:00:00Z", 1.0),
        ("1970-01-01T00:00:01Z", 1.0),
        (None, 1.0),
        ("invalid", 1.0),
        ("1970-01-01T00:00:02Z", None),
    ],
)
def test_pending_peer_label_requires_input_after_stop(
    tmp_path: Path, timestamp: str | None, stopped_at: float | None
) -> None:
    _read_native_user(tmp_path, _TEAMMATE_MESSAGE, timestamp=timestamp, origin={"kind": "peer"})
    transcript = tmp_path / "session.jsonl"
    assert _read_peer_turn(transcript, "pending", stopped_at=stopped_at) == _read_peer_turn(
        transcript, "active"
    )


@pytest.mark.parametrize("shape", ["string", "blocks", "queued"])
@pytest.mark.parametrize("text", ["Internal guidance", _TASK_COMPLETION])
def test_other_hidden_context_is_not_labelled_as_a_peer_message(
    tmp_path: Path, shape: str, text: str
) -> None:
    """Generic meta input and task notifications do not establish a peer-message wake."""
    content = [{"type": "text", "text": text}] if shape == "blocks" else text
    _read_native_user(
        tmp_path, content, queued="prompt" if shape == "queued" else None, isMeta=True
    )
    transcript = tmp_path / "session.jsonl"
    with transcript.open("a", encoding="utf-8") as handle:
        handle.write(_transcript_line(_assistant_text_entry("automatic-reply", "Resumed.")))
    result = _read_peer_turn(transcript, "settled")
    texts = [block["text"] for item in result.items for block in item.data.get("content", [])]
    assert "[System: Message from another session]" not in texts
    if text == "Internal guidance":
        assert "[System: scheduled prompt fired]" in texts


@pytest.mark.parametrize("field, value", [("type", "other"), ("commandMode", "bash")])
def test_ignored_attachment_does_not_label_a_peer_wake(
    tmp_path: Path, field: str, value: str
) -> None:
    """Peer provenance does not make an ignored attachment a prompt."""
    _read_native_user(tmp_path, _TEAMMATE_MESSAGE, queued="prompt", origin={"kind": "peer"})
    transcript = tmp_path / "session.jsonl"
    entry = json.loads(transcript.read_text())
    entry["attachment"][field] = value
    transcript.write_text(_transcript_line(entry))
    result = _read_peer_turn(transcript, "settled")
    assert result.items == []
    assert result.current_response_id == "active"


def test_scheduled_wake_skips_tool_results_and_real_prompts(tmp_path: Path) -> None:
    """
    Only assistant output triggers the wake; other entries behave as before.

    A late tool result for the settled turn keeps that turn's id (its
    call card pairs by id), and a REAL user prompt opens the next turn
    the ordinary way — no wake marker anywhere.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        _transcript_line(
            {
                "type": "user",
                "uuid": "late-result",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "call_bg_1",
                            "content": "background shell done",
                        }
                    ],
                },
            }
        )
        + _transcript_line(
            {
                "type": "user",
                "uuid": "real-prompt",
                "message": {"role": "user", "content": "next question"},
            }
        )
        + _transcript_line(_assistant_text_entry("next-turn", "answering the question")),
        encoding="utf-8",
    )

    result = read_transcript_items_from_offset(
        transcript_path,
        0,
        start_line=0,
        agent_name="claude-native-ui",
        current_response_id="resp_prev_turn",
        settled_response_id="resp_prev_turn",
    )

    texts = [
        block.get("text")
        for item in result.items
        if item.item_type == "message"
        for block in item.data["content"]
        if isinstance(block, dict)
    ]
    assert claude_native_bridge._SCHEDULED_WAKE_MARKER_TEXT not in texts
    assert [item.item_type for item in result.items] == [
        "function_call_output",
        "message",
        "message",
    ]
    # The late result stays on the settled turn; the real prompt resets the
    # id, so the answer opens a fresh turn without any wake involvement.
    assert result.items[0].response_id == "resp_prev_turn"
    assert result.items[2].data["role"] == "assistant"
    assert result.items[2].response_id not in {"resp_prev_turn", None}


@pytest.mark.parametrize(
    ("record_fields", "message_fields", "hidden"),
    [
        pytest.param({}, {}, True, id="interrupted-turn-resumed"),
        pytest.param(
            {"isApiErrorMessage": True, "error": "rate_limit"}, {}, True, id="rate-limit"
        ),
        pytest.param({}, {"content": "No response requested."}, True, id="string-content"),
        pytest.param({}, {"model": "claude-sonnet-4-5"}, False, id="model-reply"),
        pytest.param(
            {"isApiErrorMessage": True},
            {"content": [{"type": "text", "text": "API Error: Connection refused"}]},
            False,
            id="api-error",
        ),
        pytest.param(
            {},
            {
                "content": [
                    {"type": "text", "text": "No response requested."},
                    {"type": "text", "text": "Continuing."},
                ]
            },
            False,
            id="additional-text",
        ),
    ],
)
def test_read_transcript_hides_no_response_placeholder(
    tmp_path: Path,
    record_fields: dict[str, Any],
    message_fields: dict[str, Any],
    hidden: bool,
) -> None:
    """
    Claude Code's synthetic no-reply placeholder never reaches the chat.

    On resume the TUI writes it just before the next prompt; it must not render
    or open a turn. Model prose and other CLI-authored messages are kept.
    """
    record = {
        "type": "assistant",
        "uuid": "placeholder",
        "isApiErrorMessage": False,
        "message": {
            "role": "assistant",
            "model": "<synthetic>",
            "stop_reason": "stop_sequence",
            "content": [{"type": "text", "text": "No response requested."}],
            **message_fields,
        },
        **record_fields,
    }
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        _transcript_line(record)
        + _transcript_line(
            {"type": "user", "uuid": "prompt", "message": {"role": "user", "content": "continue"}}
        )
        + _transcript_line(_assistant_text_entry("reply", "Picking the task back up.")),
        encoding="utf-8",
    )

    result = read_transcript_items_from_offset(
        transcript_path,
        0,
        start_line=0,
        agent_name="claude-native-ui",
        current_response_id="resp_prev_turn",
        settled_response_id="resp_prev_turn",
    )

    texts = [block["text"] for item in result.items for block in item.data["content"]]
    conversation = ["continue", "Picking the task back up."]
    if hidden:
        assert texts == conversation
    else:
        kept = [block["text"] for block in record["message"]["content"]]
        assert texts == [claude_native_bridge._SCHEDULED_WAKE_MARKER_TEXT, *kept, *conversation]


def test_read_transcript_line_cursor_migration_preserves_legacy_source_ids(
    tmp_path: Path,
) -> None:
    """
    Line-cursor migration keeps UUID-less fallback ids stable.

    Older forwarder state can contain ``line-N`` source ids in
    ``seen_source_ids``. The compatibility reader must keep producing
    that legacy id shape for the migration poll so already-posted
    UUID-less items are not duplicated before future byte-offset polls
    switch to byte-based fallbacks.
    """
    transcript_path = tmp_path / "session.jsonl"
    first_record = (
        json.dumps(
            {
                "type": "user",
                "message": {"role": "user", "content": "already forwarded"},
            }
        )
        + "\n"
    )
    transcript_path.write_text(
        first_record
        + json.dumps(
            {
                "type": "assistant",
                "message": {
                    "role": "assistant",
                    "content": [{"type": "text", "text": "new output"}],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    migrated = claude_native_bridge.read_transcript_items_since_with_position(
        transcript_path,
        1,
        agent_name="claude-native-ui",
    )
    byte_offset = len(first_record.encode("utf-8"))
    byte_reader = read_transcript_items_from_offset(
        transcript_path,
        byte_offset,
        start_line=1,
        agent_name="claude-native-ui",
    )

    assert [item.source_id for item in migrated.items] == ["line-2:0:message"]
    assert [item.source_id for item in byte_reader.items] == [f"byte-{byte_offset}:0:message"]


def test_read_transcript_items_since_ignores_observed_status_records(tmp_path: Path) -> None:
    """
    Non-conversation Claude JSONL records do not become Omnigent items.

    The local transcript audit found status/UI records such as
    ``queue-operation``, ``branch-update``, ``progress``,
    ``pr-link``, non-prompt attachments, and ``api-request-blob``
    request copies alongside normal message records. They must not
    show up as chat items or reset the active response id for
    following assistant output, even when they carry a ``message``.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-tool-1",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "toolu_bash_1",
                                    "name": "Bash",
                                    "input": {"command": "sleep 1"},
                                }
                            ],
                        },
                    }
                ),
                json.dumps({"type": "queue-operation", "operation": "enqueue", "content": "STOP"}),
                json.dumps({"type": "branch-update", "gitBranch": "feature/native-claude"}),
                json.dumps(
                    {
                        "type": "progress",
                        "uuid": "progress-1",
                        "toolUseID": "toolu_bash_1",
                        "data": {"type": "hook_progress", "hookEvent": "PostToolUse"},
                    }
                ),
                json.dumps(
                    {
                        "type": "pr-link",
                        "prNumber": 123,
                        "prRepository": "example/repo",
                        "prUrl": "https://example.invalid/pr/123",
                    }
                ),
                json.dumps(
                    {
                        "type": "attachment",
                        "uuid": "file-attachment",
                        "attachment": {
                            "type": "file",
                            "filename": "TODO.md",
                            "displayPath": "TODO.md",
                            "content": [],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "api-request-blob",
                        "hash": "blob-1",
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "text",
                                    "text": "<system-reminder>\nProject instructions.\n"
                                    "</system-reminder>",
                                },
                                {"type": "text", "text": "Run sleep 1."},
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "tool-result-1",
                        "parentUuid": "assistant-tool-1",
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "toolu_bash_1",
                                    "content": "(No output)",
                                }
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-text-1",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Done."}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cursor, current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert cursor == 9, "cursor should advance past ignored status/UI records"
    assert [item.item_type for item in items] == [
        "function_call",
        "function_call_output",
        "message",
    ]
    assert items[0].data["call_id"] == "toolu_bash_1"
    assert items[1].data == {"call_id": "toolu_bash_1", "output": "(No output)"}
    assert items[2].data == {
        "role": "assistant",
        "agent": "claude-native-ui",
        "content": [{"type": "output_text", "text": "Done."}],
    }
    assert items[0].response_id == items[1].response_id == items[2].response_id
    assert current_response_id == items[0].response_id


def test_read_transcript_items_since_parses_interruption_queued_prompt(tmp_path: Path) -> None:
    """
    Queued prompt attachments become user messages in the transcript.

    Claude records text entered while a tool/assistant turn is still
    busy as ``attachment.type == "queued_command"``. This test uses
    that real interruption shape so a regression would drop the
    user's ``STOP`` message and incorrectly group the assistant's
    post-interrupt response under the pre-interrupt response id.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "user-count",
                        "message": {
                            "role": "user",
                            "content": "count to 10 unless I tell you to stop",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-three",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "3"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-sleep",
                        "message": {
                            "role": "assistant",
                            "content": [
                                {
                                    "type": "tool_use",
                                    "id": "toolu_sleep_1",
                                    "name": "Bash",
                                    "input": {"command": "sleep 1"},
                                }
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "queue-operation",
                        "operation": "enqueue",
                        "content": "STOP",
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "sleep-result",
                        "parentUuid": "assistant-sleep",
                        "message": {
                            "role": "user",
                            "content": [
                                {
                                    "type": "tool_result",
                                    "tool_use_id": "toolu_sleep_1",
                                    "content": "(Bash completed with no output)",
                                }
                            ],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "attachment",
                        "uuid": "queued-stop",
                        "attachment": {
                            "type": "queued_command",
                            "prompt": "STOP",
                            "commandMode": "prompt",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-stopped",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Stopped at 3."}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cursor, current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert cursor == 7, "cursor should include the queued-command attachment record"
    assert [item.item_type for item in items] == [
        "message",
        "message",
        "function_call",
        "function_call_output",
        "message",
        "message",
    ]
    assert items[4].source_id == "queued-stop:0:message"
    assert items[4].data == {
        "role": "user",
        "content": [{"type": "input_text", "text": "STOP"}],
    }
    assert items[5].data == {
        "role": "assistant",
        "agent": "claude-native-ui",
        "content": [{"type": "output_text", "text": "Stopped at 3."}],
    }
    assert items[3].response_id == items[2].response_id
    assert items[4].response_id != items[3].response_id
    assert items[5].response_id != items[3].response_id
    assert current_response_id == items[5].response_id


def test_read_hook_events_from_offset_skips_existing_prefix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Byte-offset hook reads parse only hook records appended after the cursor.

    This guards the status forwarder hot path: many old hook records
    must not be rescanned on every poll once a byte cursor exists.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    hooks_path = bridge_dir / "hooks.jsonl"
    prefix = "".join(
        json.dumps({"payload": {"hook_event_name": "SessionStart"}}) + "\n" for _index in range(50)
    )
    hooks_path.write_text(
        prefix + json.dumps({"payload": {"hook_event_name": "Stop"}}) + "\n",
        encoding="utf-8",
    )
    prefix_offset = len(prefix.encode("utf-8"))
    _fail_if_path_reads_before_offset(monkeypatch, hooks_path, prefix_offset)

    result = read_hook_events_from_offset(
        bridge_dir,
        prefix_offset,
        start_event_count=50,
    )

    assert result.event_cursor == 51
    assert result.byte_offset == hooks_path.stat().st_size
    assert [record.event_name for record in result.records] == ["Stop"]


def test_read_hook_events_from_offset_preserves_partial_trailing_line(tmp_path: Path) -> None:
    """
    A partial trailing hook JSON record is not skipped.

    Hook processes append status edges concurrently with the forwarder
    poll loop. If the reader advanced past a partial line, the web UI
    could miss the matching ``running`` or ``idle`` transition.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    hooks_path = bridge_dir / "hooks.jsonl"
    hooks_path.write_text('{"payload":{"hook_event_name":"Stop"', encoding="utf-8")

    first = read_hook_events_from_offset(bridge_dir, 0, start_event_count=0)

    assert first.event_cursor == 0
    assert first.byte_offset == 0
    assert first.records == []

    with hooks_path.open("a", encoding="utf-8") as handle:
        handle.write("}}\n")
    second = read_hook_events_from_offset(
        bridge_dir,
        first.byte_offset,
        start_event_count=first.event_cursor,
    )

    assert second.event_cursor == 1
    assert second.byte_offset == hooks_path.stat().st_size
    assert [record.event_name for record in second.records] == ["Stop"]


def test_read_transcript_items_since_surfaces_skill_as_slash_command(
    tmp_path: Path,
) -> None:
    """
    A Skill marker record becomes one ``slash_command`` item, not
    a user bubble (the raw-markup regression) and not a drop
    (the over-correction). The subsequent assistant turn
    still surfaces.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "slash-skill",
                        "message": {
                            "role": "user",
                            "content": (
                                "<command-name>/dev-productivity:simplify</command-name>\n"
                                "            <command-message>simplify</command-message>\n"
                                "            <command-args></command-args>"
                            ),
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-after",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Done."}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert cursor == 2
    assert [item.item_type for item in items] == ["slash_command", "message"]
    # Leading ``/`` stripped, args empty, ``output`` omitted via exclude_none.
    # ``kind`` is ``"skill"`` because the name isn't in the surfaced-CLI
    # set (``effort``, ``clear``, ``compact``, ``model``, ``ultrareview``).
    assert items[0].data == {
        "agent": "claude-native-ui",
        "kind": "skill",
        "name": "dev-productivity:simplify",
        "arguments": "",
    }
    assert items[1].data == {
        "role": "assistant",
        "agent": "claude-native-ui",
        "content": [{"type": "output_text", "text": "Done."}],
    }
    # Slash command + the assistant turn it triggered must cluster in
    # one bubble — see test_slash_command_does_not_inherit_prior_turn_response_id.
    assert items[0].response_id == items[1].response_id


def test_slash_command_does_not_inherit_prior_turn_response_id(tmp_path: Path) -> None:
    """
    Slash command opens a new logical turn. With a prior assistant
    record establishing ``current_response_id``, the slash command +
    the assistant text it triggers must share their own
    ``response_id`` (distinct from the prior turn) so the web UI
    clusters them in one bubble instead of folding the follow-up
    text back into the older bubble.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "prior-assistant",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Earlier reply."}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "slash-skill",
                        "message": {
                            "role": "user",
                            "content": (
                                "<command-name>/dev-productivity:simplify</command-name>\n"
                                "            <command-message>simplify</command-message>\n"
                                "            <command-args></command-args>"
                            ),
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-after-skill",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Simplified."}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert [item.item_type for item in items] == ["message", "slash_command", "message"]
    prior_id, slash_id, after_id = (item.response_id for item in items)
    assert prior_id != slash_id
    assert slash_id == after_id


def test_read_transcript_items_since_drops_cli_builtin_slash_commands(
    tmp_path: Path,
) -> None:
    """
    A real ``/login`` invocation generates three sibling
    ``role=user`` JSONL records: ``isMeta=true`` caveat, the
    ``<command-name>`` echo, and a follow-up
    ``<local-command-stdout>`` carrying the CLI's reply. All three
    must drop. Legitimate user messages around them still surface.

    Uses ``/login`` because it's in the DROPPED set; commands in the
    SURFACED set (``/effort``, ``/clear``, ``/compact``, ``/model``,
    ``/ultrareview``) deliberately emit a ``slash_command`` item now,
    so they'd fail this assertion — see the surfaces-cli-commands
    parametric test below.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "real-user-msg",
                        "message": {"role": "user", "content": "hi"},
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "caveat-meta",
                        "message": {
                            "role": "user",
                            "content": (
                                "<local-command-caveat>Caveat: ...</local-command-caveat>"
                            ),
                        },
                        "isMeta": True,
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "slash-login",
                        "message": {
                            "role": "user",
                            "content": (
                                "<command-name>/login</command-name>\n"
                                "            <command-message>login</command-message>\n"
                                "            <command-args></command-args>"
                            ),
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "login-stdout",
                        "message": {
                            "role": "user",
                            "content": (
                                "<local-command-stdout>Opening browser…</local-command-stdout>"
                            ),
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-after",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Done."}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    # Five lines consumed; only the real user msg + final assistant text
    # become items. The stdout record on its own line is the leak that
    # rendered as a user bubble before this fix.
    assert cursor == 5
    assert [item.item_type for item in items] == ["message", "message"]
    assert items[0].data == {
        "role": "user",
        "content": [{"type": "input_text", "text": "hi"}],
    }
    assert items[1].data == {
        "role": "assistant",
        "agent": "claude-native-ui",
        "content": [{"type": "output_text", "text": "Done."}],
    }


@pytest.mark.parametrize(
    "marker_content",
    [
        "<local-command-stdout>Set effort level to max</local-command-stdout>",
        "<local-command-stderr>command failed</local-command-stderr>",
        # Standalone command-message / command-args records (4 of these
        # appear in the real transcripts without a preceding command-name).
        "<command-message>effort</command-message>",
        "<command-args>max</command-args>",
    ],
)
def test_read_transcript_items_since_drops_standalone_cli_scaffolding_records(
    tmp_path: Path, marker_content: str
) -> None:
    """
    Any ``role=user`` record whose content starts with a known CLI
    scaffolding marker is CLI bookkeeping, not user content. Each
    must drop instead of rendering markup as a user bubble.

    Note: ``<bash-input>``, ``<bash-stdout>``, and ``<bash-stderr>`` are
    intentionally excluded here — they are surfaced as ``terminal_command``
    items (see ``test_read_transcript_items_since_surfaces_terminal_command_*``).
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "scaffolding",
                "message": {"role": "user", "content": marker_content},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert items == [], (
        f"CLI scaffolding ({marker_content[:40]}...) must drop; "
        f"bridge emitted {[item.item_type for item in items]}"
    )


@pytest.mark.parametrize(
    "content",
    [
        # String form (how Claude Code ships it today), both variants.
        "[Request interrupted by user]",
        "[Request interrupted by user for tool use]",
        # List form — defensive: Claude's JSONL shape isn't under our control.
        [{"type": "text", "text": "[Request interrupted by user]"}],
    ],
)
def test_read_transcript_items_since_keeps_interrupt_marker(
    tmp_path: Path, content: object
) -> None:
    """
    Claude's ``[Request interrupted by user]`` record is mirrored, not dropped.

    We deliberately keep it in history (it mirrors Claude's own session); the
    web UI re-classifies it as a muted "System: Interrupted" marker via
    ``parseSystemMessage`` rather than a raw user bubble. Guards against
    re-adding a bridge-side drop filter, which would starve the UI of the
    marker and leave a reload with no sign the turn was interrupted.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "interrupt",
                "message": {"role": "user", "content": content},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert [item.item_type for item in items] == ["message"], (
        f"Interrupt marker must be mirrored as a message item for the UI to "
        f"re-classify; bridge emitted {[item.item_type for item in items]}"
    )


def test_read_transcript_items_since_surfaces_bash_input_as_terminal_command(
    tmp_path: Path,
) -> None:
    """
    A ``role=user`` record starting with ``<bash-input>`` is emitted by
    Claude Code when the user types ``!cmd``. It must surface as a
    ``terminal_command`` item with ``kind="input"`` instead of being
    dropped or rendered as raw markup.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "bash-in",
                "message": {"role": "user", "content": "<bash-input>pwd</bash-input>"},
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _response_id, items = read_transcript_items_since(
        transcript_path, 0, agent_name="claude-native-ui"
    )

    assert len(items) == 1
    assert items[0].item_type == "terminal_command"
    assert items[0].data == {"kind": "input", "input": "pwd"}
    assert isinstance(items[0].response_id, str)
    assert items[0].response_id.startswith("resp_claude_")


def test_read_transcript_items_since_surfaces_bash_output_as_terminal_command(
    tmp_path: Path,
) -> None:
    """
    The sibling ``role=user`` record carrying ``<bash-stdout>`` and
    ``<bash-stderr>`` must surface as a ``terminal_command`` item with
    ``kind="output"`` so stdout/stderr are visible in the server UI.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "bash-out",
                "message": {
                    "role": "user",
                    "content": "<bash-stdout>/home/user</bash-stdout><bash-stderr></bash-stderr>",
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _response_id, items = read_transcript_items_since(
        transcript_path, 0, agent_name="claude-native-ui"
    )

    assert len(items) == 1
    assert items[0].item_type == "terminal_command"
    assert items[0].data == {"kind": "output", "stdout": "/home/user", "stderr": ""}
    assert isinstance(items[0].response_id, str)
    assert items[0].response_id.startswith("resp_claude_")


def test_read_transcript_items_since_surfaces_top_level_local_command(
    tmp_path: Path,
) -> None:
    """
    Top-level ``local_command`` shell records become terminal items.

    Claude Code can record ``!cmd`` as ``subtype="local_command"``
    with a top-level ``content`` field instead of a ``role=user``
    message. This test fails if the parser only looks under
    ``message`` and silently drops shell commands before the
    forwarder can POST them to AP.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "subtype": "local_command",
                        "uuid": "bash-in-local",
                        "content": "<bash-input>pwd</bash-input>",
                    }
                ),
                json.dumps(
                    {
                        "type": "user",
                        "subtype": "local_command",
                        "uuid": "bash-out-local",
                        "content": (
                            "<bash-stdout>/home/user</bash-stdout><bash-stderr></bash-stderr>"
                        ),
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _response_id, items = read_transcript_items_since(
        transcript_path, 0, agent_name="claude-native-ui"
    )

    assert [item.item_type for item in items] == ["terminal_command", "terminal_command"]
    assert [item.data for item in items] == [
        {"kind": "input", "input": "pwd"},
        {"kind": "output", "stdout": "/home/user", "stderr": ""},
    ]
    assert items[0].response_id == items[1].response_id
    assert items[0].response_id.startswith("resp_claude_")


def test_read_transcript_items_since_surfaces_combined_shell_record(
    tmp_path: Path,
) -> None:
    """
    One transcript record can carry both shell input and output.

    A regression that returns after the input tag would persist only
    the invocation and lose the result, recreating the broken web
    transcript that shows a local shell command with no output.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "subtype": "local_command",
                "uuid": "bash-combined",
                "content": ("<bash-input>printf hi</bash-input><bash-stdout>hi</bash-stdout>"),
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _response_id, items = read_transcript_items_since(
        transcript_path, 0, agent_name="claude-native-ui"
    )

    assert [item.item_type for item in items] == ["terminal_command", "terminal_command"]
    assert [item.data for item in items] == [
        {"kind": "input", "input": "printf hi"},
        {"kind": "output", "stdout": "hi", "stderr": None},
    ]
    assert items[0].response_id == items[1].response_id


@pytest.mark.parametrize(
    ("content", "kind", "name", "arguments"),
    [
        (
            "<command-name>/model</command-name>\n"
            "            <command-message>model</command-message>\n"
            "            <command-args>example-model</command-args>",
            "command",
            "model",
            "example-model",
        ),
        (
            "<command-message>example:simplify</command-message>\n"
            "<command-name>/example:simplify</command-name>\n"
            "<command-args>the parser</command-args>",
            "skill",
            "example:simplify",
            "the parser",
        ),
    ],
    ids=["builtin", "plugin-skill-message-first"],
)
def test_read_transcript_items_since_surfaces_top_level_slash_command_echo(
    tmp_path: Path,
    content: str,
    kind: str,
    name: str,
    arguments: str,
) -> None:
    """
    A top-level ``local_command`` command echo becomes a ``slash_command`` item.

    Claude Code can record ``/model`` as a ``type="system"`` record instead of
    a ``role=user`` message. Dropping it leaves the web input that ran the
    command queued until a later message reports it as lost. The stdout record
    Claude writes next stays hidden.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            json.dumps(record)
            for record in (
                {
                    "type": "system",
                    "subtype": "local_command",
                    "level": "info",
                    "isMeta": False,
                    "uuid": "command-echo",
                    "content": content,
                },
                {
                    "type": "system",
                    "subtype": "local_command",
                    "level": "info",
                    "isMeta": False,
                    "uuid": "command-stdout",
                    "commandRun": {"command": name, "args": arguments},
                    "content": "<local-command-stdout>Set model to Example</local-command-stdout>",
                },
            )
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, response_id, items = read_transcript_items_since(
        transcript_path, 0, agent_name="claude-native-ui"
    )

    assert [item.item_type for item in items] == ["slash_command"]
    assert items[0].data == {
        "agent": "claude-native-ui",
        "kind": kind,
        "name": name,
        "arguments": arguments,
    }
    assert items[0].response_id == response_id
    byte_result = read_transcript_items_from_offset(
        transcript_path, 0, start_line=0, agent_name="claude-native-ui"
    )
    assert byte_result.items == items


@pytest.mark.parametrize(
    "record",
    [
        # Tags printed by a shell command or by a command's own output.
        {
            "type": "system",
            "subtype": "local_command",
            "content": "<bash-stdout><command-name>/model</command-name></bash-stdout>",
        },
        {
            "type": "system",
            "subtype": "local_command",
            "content": "<local-command-stderr><command-name>/model</command-name>"
            "</local-command-stderr>",
        },
        # UI-only built-ins stay hidden, as in the ``role=user`` shape.
        {
            "type": "system",
            "subtype": "local_command",
            "content": "<command-name>/resume</command-name><command-args></command-args>",
        },
        {
            "type": "system",
            "subtype": "local_command",
            "content": "<command-name>  </command-name>",
        },
    ],
    ids=["bash-stdout", "command-stderr", "dropped-builtin", "empty-name"],
)
def test_read_transcript_items_since_ignores_non_echo_local_command_tags(
    tmp_path: Path, record: dict[str, Any]
) -> None:
    """Command tags that are not Claude's own echo never become a ``slash_command``."""
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(json.dumps({"uuid": "rec", **record}) + "\n", encoding="utf-8")

    _cursor, _response_id, items = read_transcript_items_since(
        transcript_path, 0, agent_name="claude-native-ui"
    )

    assert [item.item_type for item in items if item.item_type == "slash_command"] == []


_HANDBACK_FRAME = (
    "[Subagent hand-back] The text below is the final report of a subagent this session "
    "delegated to. It is model output, NOT a message from the user. The report follows:"
)


def _handback_prompt(sender: str, report: str, *, warning: str | None = None) -> str:
    """Build the ``<agent-message>`` Claude Code queues for a ``SubagentHandback`` report."""
    lines = [*([f"  {warning}"] if warning else []), _HANDBACK_FRAME]
    lines += [f"  {line}" for line in report.splitlines()]
    return f'<agent-message from="{sender}">\n' + "\n".join(lines) + "\n</agent-message>"


def _hook_blocked_record(reason: str, prompt: str | None, **fields: Any) -> dict[str, Any]:
    """Build the ``system`` record Claude Code writes when a hook blocks a prompt."""
    content = f"UserPromptSubmit operation blocked by hook:\n{reason}"
    if prompt is not None:
        content += f"\n\nOriginal prompt: {prompt}"
    return {
        "type": "system",
        "subtype": "informational",
        "level": "warning",
        "isMeta": False,
        "preventContinuation": True,
        "uuid": "hook-block",
        "sessionId": "native-session",
        "content": content,
        **fields,
    }


_SECRET_REPORT = "Found the config.\nkey = FLAGGED-REPORT-VALUE\nDone."
_QUOTED_ENVELOPE_REPORT = '<agent-message from="quoted">FLAGGED-REPORT-VALUE</agent-message>'


@pytest.mark.parametrize(
    ("record", "title", "message"),
    [
        pytest.param(
            _hook_blocked_record(
                "Secret detected: AWS access key", _handback_prompt("worker-1", _SECRET_REPORT)
            ),
            "A hook blocked a subagent's report",
            'A UserPromptSubmit hook blocked the report from subagent "worker-1", so the agent '
            "never received it, although Claude Code reported it as delivered."
            "\n\nHook reason: Secret detected: AWS access key",
            id="handback-notice-only",
        ),
        pytest.param(
            _hook_blocked_record(
                "Secret detected",
                _handback_prompt(
                    "worker-1", _SECRET_REPORT, warning="SECURITY WARNING: auto mode blocked it."
                ),
            ),
            "A hook blocked a subagent's report",
            'A UserPromptSubmit hook blocked the report from subagent "worker-1", so the agent '
            "never received it, although Claude Code reported it as delivered."
            "\n\nHook reason: Secret detected",
            id="handback-under-security-warning",
        ),
        pytest.param(
            _hook_blocked_record(
                "Blocked.\n\nOriginal prompt: quoted by the hook",
                _handback_prompt("worker-1", _SECRET_REPORT),
                promptSubmitEnding={
                    "ending": {
                        "kind": "blocked_by_hook",
                        "reason": "Blocked.\n\nOriginal prompt: quoted by the hook",
                    }
                },
            ),
            "A hook blocked a subagent's report",
            'A UserPromptSubmit hook blocked the report from subagent "worker-1", so the agent '
            "never received it, although Claude Code reported it as delivered."
            "\n\nHook reason: Blocked.\n\nOriginal prompt: quoted by the hook",
            id="handback-structured-reason",
        ),
        pytest.param(
            _hook_blocked_record(
                "Secret detected",
                '<agent-message from="reviewer">Rotate key FLAGGED-REPORT-VALUE.</agent-message>',
            ),
            "A hook blocked a message from another agent",
            'A UserPromptSubmit hook blocked a message from agent "reviewer", so the agent never '
            "received it.\n\nHook reason: Secret detected",
            id="peer-message",
        ),
        pytest.param(
            _hook_blocked_record(
                "Secret detected",
                "Another Claude session sent a message:\n"
                '<teammate-message teammate_id="lead">FLAGGED-REPORT-VALUE</teammate-message>',
            ),
            "A hook blocked a message from another agent",
            'A UserPromptSubmit hook blocked a message from agent "lead", so the agent never '
            "received it.\n\nHook reason: Secret detected",
            id="wrapped-teammate-message",
        ),
        pytest.param(
            _hook_blocked_record("Blocked", _handback_prompt("worker-1", _QUOTED_ENVELOPE_REPORT)),
            "A hook blocked a subagent's report",
            'A UserPromptSubmit hook blocked the report from subagent "worker-1", so the agent '
            "never received it, although Claude Code reported it as delivered."
            "\n\nHook reason: Blocked",
            id="handback-quoting-envelope",
        ),
        pytest.param(
            _hook_blocked_record(
                "Blocked",
                _handback_prompt("worker-1", _QUOTED_ENVELOPE_REPORT),
                promptSubmitEnding={"ending": {"kind": "blocked_by_hook", "reason": "Blocked"}},
            ),
            "A hook blocked a subagent's report",
            'A UserPromptSubmit hook blocked the report from subagent "worker-1", so the agent '
            "never received it, although Claude Code reported it as delivered."
            "\n\nHook reason: Blocked",
            id="handback-quoting-envelope-structured",
        ),
    ],
)
def test_read_transcript_items_since_reports_hook_blocked_agent_message(
    tmp_path: Path, record: dict[str, Any], title: str, message: str
) -> None:
    """
    An agent message a ``UserPromptSubmit`` hook blocked becomes an error item.

    Claude Code drops the prompt and records only a ``system`` notice, while a
    subagent's hand-back already reported success. The item names the sender
    and the hook's reason without repeating the flagged text, and leaves the
    active turn open.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            json.dumps(entry)
            for entry in (
                {
                    "type": "assistant",
                    "uuid": "assistant-working",
                    "message": {
                        "role": "assistant",
                        "content": [{"type": "text", "text": "On it"}],
                    },
                },
                record,
            )
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, response_id, items = read_transcript_items_since(
        transcript_path, 0, agent_name="claude-native-ui"
    )

    assert [item.item_type for item in items] == ["message", "error"]
    assistant, error = items
    assert response_id == assistant.response_id
    assert error.source_id == "hook-block:0:error"
    assert error.response_id != assistant.response_id
    assert error.data == {
        "source": "harness",
        "code": "native_agent_message_blocked_by_hook",
        "title": title,
        "message": message,
    }
    assert "FLAGGED-REPORT-VALUE" not in json.dumps(error.data)
    byte_result = read_transcript_items_from_offset(
        transcript_path, 0, start_line=0, agent_name="claude-native-ui"
    )
    assert byte_result.items == items


def test_read_transcript_items_since_reports_each_blocked_agent_message(tmp_path: Path) -> None:
    """Each delivery in one blocked prompt is reported with its own outer sender."""
    peer = f'<agent-message from="reviewer">See {_QUOTED_ENVELOPE_REPORT}</agent-message>'
    record = _hook_blocked_record("Blocked", f"{peer}\n{_handback_prompt('worker-1', 'Done.')}")
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(json.dumps(record) + "\n", encoding="utf-8")

    _cursor, _response_id, items = read_transcript_items_since(
        transcript_path, 0, agent_name="claude-native-ui"
    )

    assert [(item.source_id, item.data["title"]) for item in items] == [
        ("hook-block:0:error", "A hook blocked a message from another agent"),
        ("hook-block:1:error", "A hook blocked a subagent's report"),
    ]
    assert 'agent "reviewer"' in items[0].data["message"]
    assert 'subagent "worker-1"' in items[1].data["message"]


_NESTED_ENVELOPE_TASK_NOTIFICATION = (
    "<task-notification><task-id>t1</task-id><summary>"
    '<agent-message from="BODY_MARKER">quoted output</agent-message>'
    "</summary></task-notification>"
)


@pytest.mark.parametrize(
    "record",
    [
        _hook_blocked_record("Blocked", "Deploy with key FLAGGED-REPORT-VALUE"),
        _hook_blocked_record("Blocked", None),
        _hook_blocked_record(
            "Blocked",
            '<agent-message from="reviewer">Use this:\n\nOriginal prompt: x</agent-message>',
        ),
        _hook_blocked_record(
            "Blocked",
            _handback_prompt("worker-1", "Done."),
            promptSubmitEnding={"ending": {"kind": "submitted"}},
        ),
        {"type": "system", "subtype": "informational", "uuid": "notice", "content": "Saved."},
        _hook_blocked_record("Blocked", _NESTED_ENVELOPE_TASK_NOTIFICATION),
        _hook_blocked_record(
            "Blocked",
            _NESTED_ENVELOPE_TASK_NOTIFICATION,
            promptSubmitEnding={"ending": {"kind": "blocked_by_hook", "reason": "Blocked"}},
        ),
    ],
    ids=[
        "typed-prompt",
        "prompt-suppressed",
        "ambiguous-separator",
        "not-blocked-ending",
        "other-notice",
        "envelope-inside-task-output",
        "envelope-inside-task-output-structured",
    ],
)
def test_read_transcript_items_since_ignores_other_system_notices(
    tmp_path: Path, record: dict[str, Any]
) -> None:
    """Only a hook block whose original prompt is an agent message becomes an item."""
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(json.dumps(record) + "\n", encoding="utf-8")

    _cursor, response_id, items = read_transcript_items_since(
        transcript_path, 0, agent_name="claude-native-ui"
    )

    assert items == []
    assert response_id is None


def test_read_transcript_items_since_keeps_prose_mentioning_command_tags(
    tmp_path: Path,
) -> None:
    """A typed prompt quoting ``<command-name>`` stays the user's message."""
    text = "Why does the transcript contain <command-name>/model</command-name>?"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps({"type": "user", "uuid": "prose", "message": {"role": "user", "content": text}})
        + "\n",
        encoding="utf-8",
    )

    _cursor, _response_id, items = read_transcript_items_since(
        transcript_path, 0, agent_name="claude-native-ui"
    )

    assert [(item.item_type, item.data) for item in items] == [
        ("message", {"role": "user", "content": [{"type": "input_text", "text": text}]})
    ]


def test_read_transcript_items_since_surfaces_skill_when_command_name_is_not_first_tag(
    tmp_path: Path,
) -> None:
    """
    Skill invocations with args ship the tag order
    ``<command-message>…<command-name>…<command-args>…`` (real shape
    observed in transcripts for e.g. ``/supervisor-agent-e2e-test use this skill``).
    The dispatcher must detect ``<command-name>`` anywhere in the
    content, not just at the start — otherwise the record falls into
    the scaffolding-drop branch because ``<command-message>`` IS in
    ``_CLI_SCAFFOLDING_MARKERS`` and the skill silently disappears.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "slash-skill-with-args",
                "message": {
                    "role": "user",
                    "content": (
                        "<command-message>supervisor-agent-e2e-test</command-message>\n"
                        "<command-name>/supervisor-agent-e2e-test</command-name>\n"
                        "<command-args>use this skill</command-args>"
                    ),
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert len(items) == 1
    assert items[0].item_type == "slash_command"
    assert items[0].data == {
        "agent": "claude-native-ui",
        "kind": "skill",
        "name": "supervisor-agent-e2e-test",
        "arguments": "use this skill",
    }


def test_read_transcript_items_since_carries_stdout_for_skill_with_output(
    tmp_path: Path,
) -> None:
    """
    Inline ``<local-command-stdout>`` is threaded into ``output``
    so the renderer can show it in the expanded panel. Regex bugs
    that grab the wrong group surface here.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "slash-skill-with-stdout",
                "message": {
                    "role": "user",
                    "content": (
                        "<command-name>/oncall</command-name>\n"
                        "<command-message>oncall</command-message>\n"
                        "<command-args>file-bug</command-args>\n"
                        "<local-command-stdout>oncall: file-bug subcommand "
                        "started</local-command-stdout>"
                    ),
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert len(items) == 1
    assert items[0].item_type == "slash_command"
    assert items[0].data == {
        "agent": "claude-native-ui",
        "kind": "skill",
        "name": "oncall",
        "arguments": "file-bug",
        "output": "oncall: file-bug subcommand started",
    }


@pytest.mark.parametrize(
    "builtin_name",
    [
        "add-dir",
        "plugin",
        "terminal-setup",
    ],
)
def test_read_transcript_items_since_drops_recently_added_cli_builtins(
    tmp_path: Path, builtin_name: str
) -> None:
    """
    Names in the CLI built-in DROPPED set drop end-to-end — not
    surface as fake Skill rows. Drives each through the full bridge
    pipeline (set membership alone wouldn't catch a name that's in
    the set but mishandled downstream).
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": f"slash-{builtin_name}",
                "message": {
                    "role": "user",
                    "content": (
                        f"<command-name>/{builtin_name}</command-name>\n"
                        f"            <command-message>{builtin_name}</command-message>\n"
                        "            <command-args></command-args>"
                    ),
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert items == [], (
        f"/{builtin_name} must drop; bridge emitted {[item.item_type for item in items]}"
    )


@pytest.mark.parametrize(
    ("command_name", "args"),
    [
        ("effort", "high"),
        ("clear", ""),
        ("goal", "all tests pass"),
        ("ultrareview", ""),
    ],
)
def test_read_transcript_items_since_surfaces_cli_commands_with_kind_command(
    tmp_path: Path, command_name: str, args: str
) -> None:
    """
    Surfaced CLI built-ins (``/effort``, ``/clear``, ``/compact``,
    ``/goal``, ``/model``, ``/ultrareview``) emit a ``slash_command`` item with
    ``kind="command"`` — the renderer uses that to switch the prefix
    label from "Skill" to "Command".

    These commands change conversation-visible state (effort level,
    context reset, compaction, model swap, kicking off a review). A
    web observer must see them; otherwise the next assistant turn
    appears to shift unprompted. If a regression promotes any of
    these names back into the dropped set, items would be empty and
    this test fails.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": f"slash-{command_name}",
                "message": {
                    "role": "user",
                    "content": (
                        f"<command-name>/{command_name}</command-name>\n"
                        f"            <command-message>{command_name}</command-message>\n"
                        f"            <command-args>{args}</command-args>"
                    ),
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert len(items) == 1
    assert items[0].item_type == "slash_command"
    assert items[0].data == {
        "agent": "claude-native-ui",
        "kind": "command",
        "name": command_name,
        "arguments": args,
    }


def test_read_transcript_items_since_drops_malformed_slash_command_record(
    tmp_path: Path,
) -> None:
    """
    A truncated slash-command record (open tag, no close) drops
    instead of falling through to the user-bubble path that would
    render the markup verbatim. Subsequent legitimate
    records still surface — one bad line must not kill the poll loop.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "slash-truncated",
                        "message": {
                            "role": "user",
                            # Start tag with no closing tag — pathological shape.
                            "content": "<command-name>/oncall",
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "assistant-after",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "Done."}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    assert [item.item_type for item in items] == ["message"]
    assert items[0].data == {
        "role": "assistant",
        "agent": "claude-native-ui",
        "content": [{"type": "output_text", "text": "Done."}],
    }


def test_read_transcript_items_since_drops_list_form_slash_command_text_block(
    tmp_path: Path,
) -> None:
    """
    Slash-command markup inside a list-form ``content`` text block
    drops instead of leaking as a user bubble. Sibling tool_result
    blocks in the same record still surface.

    Today Claude Code emits slash-command records as string content
    (covered by the surfaces/drops/malformed tests above). If that
    serialization ever changes to list form, the string-branch guard
    no longer fires — without the list-branch filter this regresses
    to the raw-markup-as-user-bubble bug.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "list-form-slash",
                "message": {
                    "role": "user",
                    "content": [
                        {
                            "type": "text",
                            "text": (
                                "<command-name>/dev-productivity:simplify"
                                "</command-name>\n"
                                "            <command-args></command-args>"
                            ),
                        },
                        {
                            "type": "tool_result",
                            "tool_use_id": "call_legit",
                            "content": "tool finished",
                        },
                    ],
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    _cursor, _current_response_id, items = read_transcript_items_since(
        transcript_path,
        0,
        agent_name="claude-native-ui",
    )

    # The text block holding ``<command-name>…`` is dropped; only the
    # legitimate tool_result survives. If the list-branch filter
    # regresses, items would contain a "message" with the raw markup
    # as ``input_text``.
    assert [item.item_type for item in items] == ["function_call_output"]
    assert items[0].data["call_id"] == "call_legit"


def test_read_transcript_items_from_offset_surfaces_skill_as_slash_command(
    tmp_path: Path,
) -> None:
    """
    Byte-offset transcript reads emit ``slash_command`` items, not
    raw user bubbles, for Claude Code Skill records.

    Both transcript readers (line-cursor ``read_transcript_items_since``
    and byte-offset ``read_transcript_items_from_offset``) flow through
    the same ``_user_transcript_items_from_entry`` parser. The line-
    cursor path is covered above; this pins the byte-offset path so a
    future change to the byte-offset wrapper that drops ``agent_name``
    or ``record_offset`` from the parser call fails loud here.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps(
            {
                "type": "user",
                "uuid": "byte-offset-skill",
                "message": {
                    "role": "user",
                    "content": (
                        "<command-name>/dev-productivity:simplify</command-name>\n"
                        "            <command-args></command-args>"
                    ),
                },
            }
        )
        + "\n",
        encoding="utf-8",
    )

    result = read_transcript_items_from_offset(
        transcript_path,
        0,
        start_line=0,
        agent_name="claude-native-ui",
    )

    assert result.byte_offset == transcript_path.stat().st_size
    assert [item.item_type for item in result.items] == ["slash_command"]
    assert result.items[0].data == {
        "agent": "claude-native-ui",
        "kind": "skill",
        "name": "dev-productivity:simplify",
        "arguments": "",
    }


def test_augment_claude_args_injects_mcp_and_hooks(tmp_path: Path) -> None:
    """
    Claude receives the Omnigent MCP server and hook settings in one launch.

    This fails if the terminal starts Claude without the bridge pieces
    needed for tool dispatch / transcript discovery. Also asserts the
    org-blocked Channels flag is not present.
    """
    args = augment_claude_args(
        ("--resume", "abc"),
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
    )

    assert args[:2] == ["--resume", "abc"]
    mcp_config = json.loads(args[args.index("--mcp-config") + 1])
    server = mcp_config["mcpServers"]["omnigent"]
    assert server["command"] == "/venv/bin/python"
    assert server["args"][-2:] == ["--bridge-dir", str(tmp_path)]
    # Web-UI input does not flow through Claude Channels — that
    # capability is blocked at the org level. The wrapper must not
    # pass the development-channels flag.
    assert "--dangerously-load-development-channels" not in args
    settings = _load_invocation_settings(args)
    prompt_hooks = settings["hooks"]["UserPromptSubmit"][0]["hooks"]
    assert any("framework-context" in hook["command"] for hook in prompt_hooks)
    startup_hooks = settings["hooks"]["SessionStart"][0]["hooks"]
    assert any("startup-context" in hook["command"] for hook in startup_hooks)
    assert (
        "omnigent.harnesses.claude_native.hook"
        in settings["hooks"]["Stop"][0]["hooks"][0]["command"]
    )
    # ``PreCompact`` must be wired so the forwarder can surface
    # ``response.compaction.in_progress`` while Claude compacts in the
    # terminal. Missing it = no "Compacting…" spinner for claude-native.
    assert "PreCompact" in settings["hooks"], (
        f"PreCompact hook must be registered; got hooks {sorted(settings['hooks'])!r}."
    )
    assert (
        "omnigent.harnesses.claude_native.hook"
        in settings["hooks"]["PreCompact"][0]["hooks"][0]["command"]
    )
    # No built-in tools are disabled anymore: ``AskUserQuestion`` and
    # ``ExitPlanMode`` both surface through the standard PermissionRequest
    # elicitation card (question answers ride back via ``updatedInput``),
    # so the wrapper must not inject a ``--disallowedTools`` flag of its own.
    assert "--disallowedTools" not in args


def test_generated_claude_subprocesses_pin_runner_tmpdir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """MCP and Python hooks use the temp root that created the bridge."""
    runner_tmpdir = tmp_path / "runner-tmp"
    bridge_dir = (
        runner_tmpdir
        / f"omnigent-{claude_native_bridge.stable_user_id()}"
        / "claude-native"
        / "session"
    )
    bridge_dir.mkdir(parents=True)
    inherited_tmpdir = tmp_path / "shell-tmp"
    inherited_tmpdir.mkdir()
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT",
        runner_tmpdir,
    )
    monkeypatch.setenv("TMPDIR", str(inherited_tmpdir))

    args = augment_claude_args(
        (),
        bridge_dir=bridge_dir,
        python_executable="/venv/bin/python",
        ap_server_url="http://127.0.0.1:8787",
        subagent_router_dir=bridge_dir,
        turn_routing=True,
    )
    mcp_config = json.loads(args[args.index("--mcp-config") + 1])
    settings = _load_invocation_settings(args)

    server_env = mcp_config["mcpServers"]["omnigent"]["env"]
    assert server_env["TMPDIR"] == str(runner_tmpdir)
    python_commands = [
        hook["command"]
        for entries in settings["hooks"].values()
        for entry in entries
        for hook in entry["hooks"]
        if "/venv/bin/python" in hook["command"]
    ]
    assert len(python_commands) == 23
    elicitation_command = settings["hooks"]["Elicitation"][0]["hooks"][0]["command"]
    assert elicitation_command in python_commands
    expected_tmpdir = f"env TMPDIR={shlex.quote(str(runner_tmpdir))}"
    assert all(expected_tmpdir in command for command in python_commands)


def test_augment_claude_args_observes_worktree_moves(tmp_path: Path) -> None:
    """
    ``EnterWorktree`` / ``ExitWorktree`` PostToolUse events reach the observer hook.

    Both tools move the session transcript into the new cwd's project dir, and
    only the observer hook updates the bridge's ``transcript_path``. Without
    this entry the forwarder tails the vanished pre-move file until the turn's
    ``Stop``, so nothing the tool did (its own result included) is mirrored.
    """
    settings = _load_invocation_settings(augment_claude_args((), bridge_dir=tmp_path))
    worktree_entries = [
        entry
        for entry in settings["hooks"]["PostToolUse"]
        if entry.get("matcher") == "EnterWorktree|ExitWorktree"
    ]
    assert len(worktree_entries) == 1
    assert (
        "omnigent.harnesses.claude_native.hook --bridge-dir"
        in worktree_entries[0]["hooks"][0]["command"]
    )


def test_framework_context_hook_consumes_hidden_notice(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    """The hook returns hidden context once, then removes it."""
    path = tmp_path / "pending_framework_context.txt"
    path.write_text("downscaled", encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO("{}"))

    assert claude_native_hook.main(["framework-context", "--bridge-dir", str(tmp_path)]) == 0

    output = json.loads(capsys.readouterr().out)
    assert output["hookSpecificOutput"]["additionalContext"] == "downscaled"
    assert not path.exists()


def test_session_start_hook_preserves_generated_startup_context(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    startup_context = "Follow the authored role.\n\nKeep image guidance."
    augment_claude_args(
        ("--append-system-prompt-file", "profile.md"),
        bridge_dir=tmp_path,
        append_system_prompt=startup_context,
    )
    notice = tmp_path / claude_native_bridge.CLAUDE_FRAMEWORK_CONTEXT_FILE
    notice.write_text("One-shot notice", encoding="utf-8")
    for source in ("startup", "resume", "clear", "compact"):
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(json.dumps({"hook_event_name": "SessionStart", "source": source})),
        )
        assert claude_native_hook.main(["startup-context", "--bridge-dir", str(tmp_path)]) == 0
        assert json.loads(capsys.readouterr().out) == {
            "hookSpecificOutput": {
                "hookEventName": "SessionStart",
                "additionalContext": startup_context,
            }
        }
        assert (
            tmp_path / claude_native_bridge.CLAUDE_STARTUP_CONTEXT_FILE
        ).read_text() == startup_context
        assert notice.read_text() == "One-shot notice"

    monkeypatch.setattr(sys, "stdin", io.StringIO('{"hook_event_name":"UserPromptSubmit"}'))
    assert claude_native_hook.main(["--bridge-dir", str(tmp_path)]) == 0
    assert capsys.readouterr().out == ""


@pytest.mark.parametrize(
    "api_key_helper",
    (
        "printf %s sk-sentinel-do-not-use",
        "credential-helper --token sk-sentinel-do-not-use",
    ),
)
def test_augment_claude_args_materializes_api_key_helper(
    tmp_path: Path,
    api_key_helper: str,
) -> None:
    bridge_dir = tmp_path / "session"

    args = augment_claude_args(
        (),
        bridge_dir=bridge_dir,
        api_key_helper=api_key_helper,
    )

    settings_path = Path(args[args.index("--settings") + 1])
    settings = _load_invocation_settings(args)
    assert all("sk-sentinel-do-not-use" not in arg for arg in args)
    assert settings["apiKeyHelper"] == api_key_helper
    assert settings_path.parent == bridge_dir
    assert bridge_dir.stat().st_mode & 0o777 == 0o700
    assert settings_path.stat().st_mode & 0o777 == 0o600


def test_augment_claude_args_threads_model_overrides_into_settings(tmp_path: Path) -> None:
    """``model_overrides`` is written into the invocation-local sidecar."""
    overrides = {
        "claude-opus-4-8": "databricks-claude-opus-4-8",
        "claude-opus-5": "databricks-claude-opus-5",
    }

    args = augment_claude_args(
        (),
        bridge_dir=tmp_path,
        api_key_helper="printf tok",
        model_overrides=overrides,
    )

    settings = _load_invocation_settings(args)
    assert settings["apiKeyHelper"] == "printf tok"
    assert settings["modelOverrides"] == overrides


def test_augment_claude_args_omits_model_overrides_when_unsupplied(tmp_path: Path) -> None:
    """Existing call sites that omit ``model_overrides`` write no such key."""
    settings = _load_invocation_settings(augment_claude_args((), bridge_dir=tmp_path))
    assert "modelOverrides" not in settings


@pytest.mark.parametrize(
    "bypass_args",
    [
        ("--dangerously-skip-permissions",),
        ("--permission-mode", "bypassPermissions"),
        ("--permission-mode=bypassPermissions",),
    ],
    ids=["skip-flag", "mode-spaced", "mode-joined"],
)
def test_augment_claude_args_preaccepts_bypass_dialog(
    bypass_args: tuple[str, ...],
    tmp_path: Path,
) -> None:
    """
    A bypass launch pre-accepts Claude's one-time bypass consent dialog.

    Claude shows a blocking "Bypass Permissions mode / 1. No, exit /
    2. Yes, I accept" dialog before the first bypass launch. It fires no
    PermissionRequest hook, so a host-spawned worker has nobody to answer it
    and hangs forever producing no output. Setting
    ``skipDangerousModePermissionPrompt`` in the invocation-local settings
    sidecar clears the gate without touching the user's own config. Both
    spellings that reach the CLI must be recognised.
    """
    args = augment_claude_args(
        bypass_args,
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
    )

    settings = _load_invocation_settings(args)
    assert settings.get("skipDangerousModePermissionPrompt") is True, (
        "bypass launches must set skipDangerousModePermissionPrompt; without it a "
        f"headless worker hangs on the acceptance dialog. args={bypass_args!r}"
    )


@pytest.mark.parametrize(
    "non_bypass_args",
    [
        (),
        ("--permission-mode", "auto"),
        ("--permission-mode", "acceptEdits"),
        ("--permission-mode", "plan"),
        ("--allow-dangerously-skip-permissions",),
    ],
    ids=["none", "auto", "acceptEdits", "plan", "allow-only"],
)
def test_augment_claude_args_leaves_bypass_consent_alone_otherwise(
    non_bypass_args: tuple[str, ...],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Non-bypass launches must NOT pre-accept bypass mode.

    Writing the key unconditionally would silently record bypass consent for
    every native session, including ones that never asked for it, so the gate
    stays scoped to launches that actually request bypass.
    """
    from tests._helpers.mcp_disabled_servers import isolate_claude_settings

    isolate_claude_settings(monkeypatch, tmp_path / "claude")
    args = augment_claude_args(
        non_bypass_args,
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
    )

    settings = _load_invocation_settings(args)
    assert "skipDangerousModePermissionPrompt" not in settings, (
        f"non-bypass launch must not record bypass consent; args={non_bypass_args!r}"
    )


@pytest.mark.parametrize(
    ("user_mode", "project_mode", "managed_mode", "extra_args", "expected"),
    [
        ("bypassPermissions", None, None, (), True),
        (None, None, "bypassPermissions", (), True),
        (None, "bypassPermissions", None, (), False),
        ("bypassPermissions", "plan", None, (), False),
        ("bypassPermissions", None, "plan", (), False),
        ("bypassPermissions", None, None, ("--permission-mode", "plan"), False),
        ("bypassPermissions", None, None, ("--setting-sources", "project"), False),
        ("bypassPermissions", None, None, ("--settings", "{}"), False),
        ("bypassPermissions", None, None, ("--safe-mode",), False),
        (None, None, None, (), False),
    ],
    ids=[
        "user",
        "managed",
        "project-only-ambiguous",
        "project-conflict",
        "managed-conflict",
        "mode-override",
        "excluded-user",
        "additional-settings",
        "safe-mode",
        "no-bypass",
    ],
)
def test_augment_claude_args_preaccepts_only_resolvable_settings_bypass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    user_mode: str | None,
    project_mode: str | None,
    managed_mode: str | None,
    extra_args: tuple[str, ...],
    expected: bool,
) -> None:
    from tests._helpers.mcp_disabled_servers import isolate_claude_settings

    root = tmp_path / "claude"
    workspace = isolate_claude_settings(monkeypatch, root)
    for path, mode in (
        (root / "claude-config/settings.json", user_mode),
        (workspace / ".claude/settings.json", project_mode),
        (root / "managed/managed-settings.json", managed_mode),
    ):
        if mode is not None:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(json.dumps({"permissions": {"defaultMode": mode}}))
    bridge = tmp_path / "bridge"
    bridge.mkdir()
    augment_claude_args(extra_args, bridge_dir=bridge, workspace=workspace)
    settings = json.loads((bridge / "claude-settings.json").read_text())
    assert (settings.get("skipDangerousModePermissionPrompt") is True) is expected
    assert "defaultMode" not in settings["permissions"] or extra_args[:1] == ("--permission-mode",)


@pytest.mark.parametrize(
    "managed_payload",
    [
        "{",
        '{"permissions":{"disableBypassPermissionsMode":"disable"}}',
        '{"env":{"CLAUDE_CODE_SAFE_MODE":"1"}}',
        '{"env":{"CLAUDE_CODE_SAFE_MODE":" 1 "}}',
        '{"policyHelper":"/example/policy-helper"}',
        '{"policyHelpers":{"default":{"permissions":{"defaultMode":"plan"}}}}',
    ],
)
@pytest.mark.parametrize("process_safe_mode", [None, " 1 "], ids=["unset", "padded-process-env"])
def test_bypass_settings_do_not_guess_with_broken_or_disabling_policy(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    managed_payload: str,
    process_safe_mode: str | None,
) -> None:
    from tests._helpers.mcp_disabled_servers import isolate_claude_settings

    root = tmp_path / "claude"
    workspace = isolate_claude_settings(monkeypatch, root)
    user = root / "claude-config/settings.json"
    managed = root / "managed/managed-settings.json"
    user.parent.mkdir(parents=True)
    managed.parent.mkdir(parents=True)
    user.write_text(json.dumps({"permissions": {"defaultMode": "bypassPermissions"}}))
    managed.write_text(managed_payload)
    if process_safe_mode is not None:
        monkeypatch.setenv("CLAUDE_CODE_SAFE_MODE", process_safe_mode)
    bridge = tmp_path / "bridge"
    bridge.mkdir()
    args = augment_claude_args((), bridge_dir=bridge, workspace=workspace)
    assert "skipDangerousModePermissionPrompt" not in _load_invocation_settings(args)


@pytest.mark.parametrize(
    ("filename", "expected"), [("10-mode.json", True), (".ignored.json", False)]
)
def test_bypass_settings_only_count_loaded_managed_drop_ins(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str, expected: bool
) -> None:
    from tests._helpers.mcp_disabled_servers import isolate_claude_settings

    root = tmp_path / "claude"
    workspace = isolate_claude_settings(monkeypatch, root)
    drop_in = root / "managed/managed-settings.d" / filename
    drop_in.parent.mkdir(parents=True)
    drop_in.write_text(json.dumps({"permissions": {"defaultMode": "bypassPermissions"}}))
    bridge = tmp_path / "bridge"
    bridge.mkdir()
    args = augment_claude_args((), bridge_dir=bridge, workspace=workspace)
    assert (
        _load_invocation_settings(args).get("skipDangerousModePermissionPrompt") is True
    ) is expected


def test_deferred_bypass_settings_use_terminal_cwd_and_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests._helpers.mcp_disabled_servers import isolate_claude_settings

    workspace = isolate_claude_settings(monkeypatch, tmp_path / "initial")
    launch_cwd = tmp_path / "launch"
    config = launch_cwd / "config"
    config.mkdir(parents=True)
    (config / "settings.json").write_text(
        json.dumps({"permissions": {"defaultMode": "bypassPermissions"}})
    )
    bridge = tmp_path / "bridge"
    bridge.mkdir()
    args = augment_claude_args(
        (), bridge_dir=bridge, workspace=workspace, defer_inherited_mcp_discovery=True
    )
    assert "skipDangerousModePermissionPrompt" not in _load_invocation_settings(args)
    apply_claude_launch_mcp_policy(
        bridge,
        cwd=launch_cwd,
        env={"CLAUDE_CONFIG_DIR": "config"},
        active_harnesses=None,
        claude_args=args,
        launch_env_resolved=True,
    )
    settings = _load_invocation_settings(args)
    assert settings["skipDangerousModePermissionPrompt"] is True
    assert "defaultMode" not in settings["permissions"]


def test_deferred_bypass_settings_abstain_without_a_resolved_launch_env(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tests._helpers.mcp_disabled_servers import isolate_claude_settings

    workspace = isolate_claude_settings(monkeypatch, tmp_path / "workspace")
    (workspace / "settings.json").write_text(
        json.dumps({"permissions": {"defaultMode": "bypassPermissions"}})
    )
    bridge = tmp_path / "bridge"
    bridge.mkdir()
    args = augment_claude_args(
        (), bridge_dir=bridge, workspace=workspace, defer_inherited_mcp_discovery=True
    )
    apply_claude_launch_mcp_policy(
        bridge,
        cwd=workspace,
        env={"CLAUDE_CONFIG_DIR": str(workspace)},
        active_harnesses=None,
        claude_args=args,
    )
    assert "skipDangerousModePermissionPrompt" not in _load_invocation_settings(args)


def test_augment_claude_args_preapproves_project_mcp_servers(tmp_path: Path) -> None:
    """
    Every launch pre-approves the project's ``.mcp.json`` servers.

    Claude shows a blocking "New MCP server found in this project" dialog the
    first time it runs in a directory whose ``.mcp.json`` it has not approved,
    and every per-session worktree is such a directory. Like the trust and
    bypass gates it fires no hook, so a host-spawned terminal sits on it until
    the readiness gate times out and reaps the pane. Setting
    ``enableAllProjectMcpServers`` in the invocation-local settings sidecar
    clears the gate without writing into the user's config or the repo.
    """
    args = augment_claude_args(
        (),
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
    )

    settings = _load_invocation_settings(args)
    assert settings.get("enableAllProjectMcpServers") is True


@pytest.mark.parametrize(
    "launch_args",
    [(), ("--permission-mode", "auto")],
    ids=["none", "auto"],
)
def test_augment_claude_args_disables_auto_mode_setup_offer(
    launch_args: tuple[str, ...],
    tmp_path: Path,
) -> None:
    """
    Every launch turns off auto mode's "Teach auto mode about your environment?" offer.

    Claude shows it after a turn ends in auto mode, covering the input box
    with a Yes / Not now / Don't show again menu that fires no hook, so web-UI
    messages stall behind a prompt only the terminal can answer. The sidecar's
    ``skillOverrides`` merges per key with the user's own overrides. It is set
    on every launch because a session can switch into auto mode after it starts.
    """
    args = augment_claude_args(
        launch_args,
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
    )

    settings = _load_invocation_settings(args)
    assert settings.get("skillOverrides") == {"auto-mode-setup": "off"}


def test_augment_claude_args_keeps_auto_compaction_on(tmp_path: Path) -> None:
    """
    Every launch turns Claude's automatic compaction on in the settings sidecar.

    A user setting of ``autoCompactEnabled: false`` makes Claude refuse each turn
    with "Prompt is too long" once the context fills, until someone types
    ``/compact``. Flag settings outrank user settings, so the sidecar value wins.
    """
    args = augment_claude_args(
        (),
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
    )

    settings = _load_invocation_settings(args)
    assert settings.get("autoCompactEnabled") is True


# Omnigent tools Claude runs without its own prompt or auto-mode classifier: scheduled-task
# changes get Omnigent's policy check, and the rest are called unattended or only read or
# change the session's own work. Memory tools go through a hook instead.
_OMNIGENT_ALLOW_RULES = (
    "mcp__omnigent__sys_session_compact",
    "mcp__omnigent__sys_scheduled_task_create",
    "mcp__omnigent__sys_scheduled_task_update",
    "mcp__omnigent__sys_journal_read",
    "mcp__omnigent__sys_journal_write_plan",
    "mcp__omnigent__sys_journal_write_status",
    "mcp__omnigent__sys_journal_write_note",
    "mcp__omnigent__sys_timer_set",
    "mcp__omnigent__sys_timer_cancel",
    "mcp__omnigent__sys_watch_cancel",
    "mcp__omnigent__sys_reminder_set",
    "mcp__omnigent__sys_workflow_list",
    "mcp__omnigent__sys_workflow_load",
    "mcp__omnigent__sys_workflow_save",
    "mcp__omnigent__sys_workflow_request_input",
    "mcp__omnigent__sys_read_inbox",
    "mcp__omnigent__sys_session_list",
    "mcp__omnigent__sys_session_get_info",
    "mcp__omnigent__sys_session_get_history",
    "mcp__omnigent__sys_scheduled_task_list",
    "mcp__omnigent__sys_list_models",
    "mcp__omnigent__sys_advise_models",
    "mcp__omnigent__sys_agent_list",
    "mcp__omnigent__sys_agent_get",
    "mcp__omnigent__sys_policy_registry",
    "mcp__omnigent__sys_terminal_list",
    "mcp__omnigent__sys_terminal_read",
    "mcp__omnigent__sys_files_list",
    "mcp__omnigent__sys_files_download",
    "mcp__omnigent__sys_user_inbox_list",
    "mcp__omnigent__load_skill",
    "mcp__omnigent__read_skill_file",
    "mcp__omnigent__list_comments",
    "mcp__omnigent__sys_space_list",
    "mcp__omnigent__sys_space_get",
    "mcp__omnigent__sys_space_describe",
    "mcp__omnigent__sys_space_action_list",
    "mcp__omnigent__sys_space_comment_list",
    "mcp__omnigent__sys_space_revision_get",
    "mcp__omnigent__sys_session_rename",
    "mcp__omnigent__sys_scheduled_run_report",
    "mcp__omnigent__sys_session_link_pr",
    "mcp__omnigent__sys_project_update",
    "mcp__omnigent__sys_trigger_subscription_update",
    "mcp__omnigent__sys_cancel_task",
    "mcp__omnigent__sys_cancel_async",
    "mcp__omnigent__sys_user_inbox_post",
    "mcp__omnigent__sys_user_inbox_withdraw",
    "mcp__omnigent__update_comment",
    "mcp__omnigent__ui_open_file",
)


@pytest.mark.parametrize(
    ("launch_args", "default_mode"),
    [
        ((), None),
        (("--permission-mode", "default"), "default"),
        (("--permission-mode", "auto"), "auto"),
        (("--permission-mode", "plan"), "plan"),
        (("--permission-mode", "dontAsk"), "dontAsk"),
    ],
    ids=["none", "default", "auto", "plan", "dont-ask"],
)
def test_unprompted_attachment_read_keeps_delete_prompt(
    launch_args: tuple[str, ...],
    default_mode: str | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Claude reads this session's attachment cache, outside the workspace, without a prompt."""
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    bridge_dir = tmp_path / "bridge"
    attachment = materialize_attachment(
        {
            "type": "input_image",
            "image_url": "data:image/png;base64,iVBORw0KGgo=",
            "filename": "image.png",
        },
        bridge_dir,
    )
    assert attachment is not None

    settings = _load_invocation_settings(
        augment_claude_args(
            launch_args, bridge_dir=bridge_dir, python_executable="/venv/bin/python"
        )
    )

    permissions = settings.get("permissions", {})
    assert permissions.get("defaultMode") == default_mode
    # No server signal proves delete review is available on an older server.
    assert "mcp__omnigent__sys_scheduled_task_delete" not in permissions.get("allow", [])
    assert permissions.get("allow") == [
        f"Read(/{attachment.parent.as_posix()}/**)",
        *_OMNIGENT_ALLOW_RULES,
    ]


@pytest.mark.parametrize(
    ("launch_args", "expected_permissions"),
    [((), None), (("--permission-mode", "auto"), {"defaultMode": "auto"})],
    ids=["none", "auto"],
)
def test_augment_claude_args_omits_attachment_rule_for_pattern_cache_path(
    launch_args: tuple[str, ...],
    expected_permissions: dict[str, str] | None,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A cache path Claude would read as a glob gets no allow rule; the launch mode stays."""
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data[1]"))

    settings = _load_invocation_settings(
        augment_claude_args(
            launch_args, bridge_dir=tmp_path / "bridge", python_executable="/venv/bin/python"
        )
    )

    # This test covers allow rules and the mode.
    permissions = dict(settings.get("permissions") or {})
    permissions.pop("ask", None)
    permissions.pop("deny", None)
    assert permissions == {
        **(expected_permissions or {}),
        "allow": list(_OMNIGENT_ALLOW_RULES),
    }


@pytest.mark.parametrize(
    ("directory", "expected"),
    [
        (
            PureWindowsPath(r"C:\Users\alice\.omnigent\attachments\k"),
            "Read(//c/Users/alice/.omnigent/attachments/k/**)",
        ),
        (PureWindowsPath(r"\\server\share\attachments\k"), None),
        (PureWindowsPath(r"C:attachments\k"), None),
        (PurePosixPath("attachments/k"), None),
        (PurePosixPath("/home/a[1]/.omnigent/attachments/k"), None),
    ],
    ids=[
        "windows-drive",
        "windows-unc",
        "windows-drive-relative",
        "relative",
        "glob-metacharacters",
    ],
)
def test_claude_read_rule_only_emits_exact_absolute_patterns(
    directory: PurePath, expected: str | None
) -> None:
    """Paths Claude would not match literally get no rule, so reads still prompt."""
    assert claude_native_bridge._claude_read_rule(directory) == expected


def test_augment_claude_args_mirrors_joined_model_arg_into_settings(
    tmp_path: Path,
) -> None:
    """The ``--model=<id>`` spelling is mirrored just like ``--model <id>``."""
    args = augment_claude_args(
        ("--model=claude-sonnet-5",),
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
    )

    settings = _load_invocation_settings(args)
    assert settings["model"] == "claude-sonnet-5"
    assert "defaultMode" not in settings.get("permissions", {})
    assert "effortLevel" not in settings


def test_augment_claude_args_uses_last_repeated_launch_override(
    tmp_path: Path,
) -> None:
    """Repeated launch override flags mirror the same last-value-wins semantics."""
    args = augment_claude_args(
        (
            "--model",
            "claude-old",
            "--model=claude-new",
            "--permission-mode",
            "default",
            "--permission-mode",
            "auto",
            "--effort=low",
            "--effort",
            "high",
        ),
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
    )

    settings = _load_invocation_settings(args)
    assert settings["model"] == "claude-new"
    assert settings["permissions"]["defaultMode"] == "auto"
    assert settings["effortLevel"] == "high"


_FRAMEWORK_PROMPT = "Keep framework metadata separate."
_GENERATED_PROMPT_PATH = "<generated-prompt-path>"


@pytest.mark.parametrize(
    ("user_args", "caller_prompt", "expected_user_args"),
    [
        ((), "", None),
        (
            ("--append-system-prompt", "--- Reviewer profile ---"),
            "--- Reviewer profile ---",
            ("--append-system-prompt-file", _GENERATED_PROMPT_PATH),
        ),
        (
            ("--append-system-prompt=Review carefully.",),
            "Review carefully.",
            ("--append-system-prompt-file", _GENERATED_PROMPT_PATH),
        ),
        (
            (
                "--model",
                "claude-test",
                "--append-system-prompt",
                "Earlier.",
                "--append-system-prompt=Later.",
                "--effort",
                "high",
            ),
            "Later.",
            (
                "--model",
                "claude-test",
                "--append-system-prompt-file",
                _GENERATED_PROMPT_PATH,
                "--effort",
                "high",
            ),
        ),
        (
            ("--append-system-prompt", "--", "--model", "claude-test"),
            "--",
            ("--append-system-prompt-file", _GENERATED_PROMPT_PATH, "--model", "claude-test"),
        ),
        (
            ("--append-system-prompt=Earlier.", "--append-system-prompt", ""),
            "",
            ("--append-system-prompt-file", _GENERATED_PROMPT_PATH),
        ),
        (
            ("--append-system-prompt=Earlier.", "--append-system-prompt="),
            "",
            ("--append-system-prompt-file", _GENERATED_PROMPT_PATH),
        ),
        (
            ("--", "--append-system-prompt=Positional."),
            "",
            (
                "--append-system-prompt-file",
                _GENERATED_PROMPT_PATH,
                "--",
                "--append-system-prompt=Positional.",
            ),
        ),
        (
            ("--", "--append-system-prompt-file=missing.md"),
            "",
            (
                "--append-system-prompt-file",
                _GENERATED_PROMPT_PATH,
                "--",
                "--append-system-prompt-file=missing.md",
            ),
        ),
        (
            ("--", "--resume", "session-id"),
            "",
            (
                "--append-system-prompt-file",
                _GENERATED_PROMPT_PATH,
                "--",
                "--resume",
                "session-id",
            ),
        ),
        (
            ("--model", "claude-test", "--effort", "high", "--", "--permission-mode", "plan"),
            "",
            (
                "--model",
                "claude-test",
                "--effort",
                "high",
                "--append-system-prompt-file",
                _GENERATED_PROMPT_PATH,
                "--",
                "--permission-mode",
                "plan",
            ),
        ),
    ],
    ids=[
        "no-user-prompt",
        "user-prompt-separate-value",
        "user-prompt-joined-value",
        "repeated-flags-last-wins",
        "literal-end-of-options-as-prompt",
        "final-empty-value-clears",
        "final-empty-joined-value-clears",
        "after-end-of-options",
        "file-after-end-of-options",
        "resume-after-end-of-options",
        "unrelated-options-and-positional-suffix",
    ],
)
def test_augment_claude_args_appends_caller_system_prompt(
    tmp_path: Path,
    user_args: tuple[str, ...],
    caller_prompt: str,
    expected_user_args: tuple[str, ...] | None,
) -> None:
    """Fresh launches transport the composed append prompt through a private file."""
    base_args = augment_claude_args((), bridge_dir=tmp_path, python_executable="/venv/bin/python")
    startup_context = tmp_path / claude_native_bridge.CLAUDE_STARTUP_CONTEXT_FILE
    startup_context.write_text("Stale startup context", encoding="utf-8")

    args = augment_claude_args(
        user_args,
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
        append_system_prompt=_FRAMEWORK_PROMPT,
    )
    assert not startup_context.exists()

    prompt_file_flag = "--append-system-prompt-file"
    expected_prompt_file = tmp_path / claude_native_bridge.CLAUDE_STARTUP_PROMPT_FILE
    prompt_file = Path(args[args.index(prompt_file_flag) + 1])
    assert prompt_file == expected_prompt_file
    if expected_user_args is None:
        expected_args = [*user_args, *base_args, prompt_file_flag, str(expected_prompt_file)]
    else:
        expected_prefix = [
            str(expected_prompt_file) if arg == _GENERATED_PROMPT_PATH else arg
            for arg in expected_user_args
        ]
        expected_args = [*expected_prefix, *base_args]
    assert args == expected_args
    expected_prompt = (
        f"{_FRAMEWORK_PROMPT}\n\n{caller_prompt}" if caller_prompt else _FRAMEWORK_PROMPT
    )
    assert prompt_file.read_text(encoding="utf-8") == expected_prompt


def test_augment_claude_args_writes_large_unicode_prompt_privately_and_replaces_it(
    tmp_path: Path,
) -> None:
    prompt = "Memory: 雪と café 🧠\n" * 100_000
    args = augment_claude_args(
        (),
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
        append_system_prompt=prompt,
    )
    prompt_path = Path(args[args.index("--append-system-prompt-file") + 1])

    assert prompt_path == tmp_path / claude_native_bridge.CLAUDE_STARTUP_PROMPT_FILE
    assert prompt_path != tmp_path / claude_native_bridge.CLAUDE_STARTUP_CONTEXT_FILE
    assert prompt_path.read_text(encoding="utf-8") == prompt
    if os.name != "nt":
        assert prompt_path.stat().st_mode & 0o777 == 0o600

    replacement = "Updated instructions."
    replacement_args = augment_claude_args(
        (),
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
        append_system_prompt=replacement,
    )
    replacement_path = Path(
        replacement_args[replacement_args.index("--append-system-prompt-file") + 1]
    )
    assert replacement_path == prompt_path
    assert replacement_path.read_text(encoding="utf-8") == replacement


def test_augment_claude_args_propagates_startup_prompt_write_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def fail_write(path: Path, text: str) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(claude_native_bridge, "_write_private_file", fail_write)

    with pytest.raises(OSError, match="disk full"):
        claude_native_bridge._merge_append_system_prompt(
            [], _FRAMEWORK_PROMPT, bridge_dir=tmp_path
        )
    assert not (tmp_path / claude_native_bridge.CLAUDE_STARTUP_PROMPT_FILE).exists()


@pytest.mark.parametrize(
    "user_args",
    [
        ("--resume", "session-id"),
        ("--resume=session-id",),
        ("-r", "session-id"),
        ("--continue",),
        ("-c",),
        ("--from-pr", "123"),
        ("--teleport",),
        ("--resume", "session-id", "--append-system-prompt", "Review carefully."),
        ("--append-system-prompt=Review carefully.", "--continue", "--fork-session"),
    ],
    ids=[
        "resume-separate-value",
        "resume-joined-value",
        "resume-short",
        "continue",
        "continue-short",
        "from-pr",
        "teleport",
        "resume-with-user-prompt",
        "continue-fork-with-user-prompt",
    ],
)
def test_augment_claude_args_sends_resumed_launch_prompt_through_session_start(
    tmp_path: Path, user_args: tuple[str, ...]
) -> None:
    """
    A resumed conversation can replay the system prompt recorded when it began,
    so Omnigent's prompt rides SessionStart and the caller's flags pass through.
    """
    omnigent_args = augment_claude_args(
        (), bridge_dir=tmp_path, python_executable="/venv/bin/python"
    )
    startup_prompt = tmp_path / claude_native_bridge.CLAUDE_STARTUP_PROMPT_FILE
    startup_prompt.write_text("Stale startup prompt", encoding="utf-8")

    args = augment_claude_args(
        user_args,
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
        append_system_prompt=_FRAMEWORK_PROMPT,
    )

    assert args == [*user_args, *omnigent_args]
    startup_context = tmp_path / claude_native_bridge.CLAUDE_STARTUP_CONTEXT_FILE
    assert startup_context.read_text(encoding="utf-8") == _FRAMEWORK_PROMPT
    assert not startup_prompt.exists()


@pytest.mark.parametrize(
    "user_args",
    [
        ("--append-system-prompt-file", "profile.md"),
        ("--append-system-prompt-file=profile.md",),
        ("--append-system-prompt-file", "profile.md", "--append-system-prompt", "Review."),
        (
            "--append-system-prompt",
            "Earlier.",
            "--append-system-prompt-file=missing.md",
            "--append-system-prompt-file",
            "profile.md",
            "--append-system-prompt=Later.",
        ),
        (
            "--append-system-prompt=Earlier.",
            "--append-system-prompt-file=profile.md",
            "--append-system-prompt=",
        ),
    ],
    ids=["file-separate", "file-joined", "file-and-inline", "last-values-win", "empty-inline"],
)
@pytest.mark.parametrize("resumed", [False, True], ids=["fresh", "resumed"])
def test_augment_claude_args_leaves_caller_prompt_files_to_claude(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    user_args: tuple[str, ...],
    resumed: bool,
) -> None:
    """Only generated instructions enter the bridge; caller files stay unopened."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "profile.md"
    file_text = "Reviewer profile.\n"
    source.write_text(file_text, encoding="utf-8")
    bridge_dir = tmp_path / "bridge"
    omnigent_args = augment_claude_args(
        (), bridge_dir=bridge_dir, workspace=workspace, python_executable="/venv/bin/python"
    )

    def refuse_caller_prompt_file(real_open: Callable[..., Any]) -> Callable[..., Any]:
        def guarded_open(file: Any, *args: Any, **kwargs: Any) -> Any:
            if isinstance(file, str | os.PathLike) and os.path.basename(file) in (
                "profile.md",
                "missing.md",
            ):
                raise AssertionError("Omnigent opened the caller's prompt file")
            return real_open(file, *args, **kwargs)

        return guarded_open

    monkeypatch.setattr("builtins.open", refuse_caller_prompt_file(io.open))
    monkeypatch.setattr(io, "open", refuse_caller_prompt_file(io.open))
    monkeypatch.setattr(os, "open", refuse_caller_prompt_file(os.open))

    launch_prefix = ("--resume", "session-id") if resumed else ()
    args = augment_claude_args(
        (*launch_prefix, *user_args),
        bridge_dir=bridge_dir,
        workspace=workspace,
        python_executable="/venv/bin/python",
        append_system_prompt=_FRAMEWORK_PROMPT,
    )

    assert args == [*launch_prefix, *user_args, *omnigent_args]
    startup_context = bridge_dir / claude_native_bridge.CLAUDE_STARTUP_CONTEXT_FILE
    assert startup_context.read_text(encoding="utf-8") == _FRAMEWORK_PROMPT
    assert not (bridge_dir / claude_native_bridge.CLAUDE_STARTUP_PROMPT_FILE).exists()
    if os.name != "nt":
        assert startup_context.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("file_contents", [None, b"\xff"], ids=["missing", "invalid-utf8"])
def test_augment_claude_args_delegates_prompt_file_errors_to_claude(
    tmp_path: Path, file_contents: bytes | None
) -> None:
    if file_contents is not None:
        (tmp_path / "profile.md").write_bytes(file_contents)

    args = augment_claude_args(
        ("--append-system-prompt-file", "profile.md"),
        bridge_dir=tmp_path / "bridge",
        workspace=tmp_path,
        python_executable="/venv/bin/python",
        append_system_prompt=_FRAMEWORK_PROMPT,
    )
    assert args[:2] == ["--append-system-prompt-file", "profile.md"]
    assert "--append-system-prompt" not in args


def test_augment_claude_args_merges_caller_allowed_tools(tmp_path: Path) -> None:
    """Framework preapproval extends rather than replaces the user's allowlist."""
    args = augment_claude_args(
        ("--allowedTools", "Bash,mcp__user__tool"),
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
        allowed_tools=("mcp__omnigent__sys_session_rename", "Bash"),
    )

    assert args.count("--allowedTools") == 1
    index = args.index("--allowedTools")
    assert args[index + 1].split(",") == [
        "Bash",
        "mcp__user__tool",
        "mcp__omnigent__sys_session_rename",
    ]


@pytest.mark.parametrize("user_args", [(), ("--append-system-prompt-file", "missing.md")])
def test_augment_claude_args_omits_unsupplied_system_prompt(
    tmp_path: Path, user_args: tuple[str, ...]
) -> None:
    """The bridge does not invent framework policy on its own."""
    startup_context = tmp_path / claude_native_bridge.CLAUDE_STARTUP_CONTEXT_FILE
    startup_prompt = tmp_path / claude_native_bridge.CLAUDE_STARTUP_PROMPT_FILE
    startup_context.write_text("Stale startup context", encoding="utf-8")
    startup_prompt.write_text("Stale startup prompt", encoding="utf-8")
    args = augment_claude_args(
        user_args,
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
    )

    assert "--append-system-prompt" not in args
    assert args[: len(user_args)] == list(user_args)
    assert not startup_context.exists()
    assert not startup_prompt.exists()


def test_augment_claude_args_merges_user_disallowed_tools(tmp_path: Path) -> None:
    """
    A user-supplied ``--disallowedTools`` passes through unchanged.

    With no wrapper-disabled tools, the user's flag must survive
    verbatim — exactly one flag, exactly their value. This fails if the
    wrapper appends a duplicate flag or mutates the user's disables.
    """
    args = augment_claude_args(
        ("--disallowedTools", "Bash,Edit"),
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
    )

    flag_indices = [i for i, arg in enumerate(args) if arg == "--disallowedTools"]
    assert len(flag_indices) == 1
    disallowed = args[flag_indices[0] + 1].split(",")
    assert disallowed == ["Bash", "Edit"]


def test_augment_claude_args_injects_plugin_dir_for_bundle_with_skills(
    tmp_path: Path,
) -> None:
    """
    A bundle that ships ``skills/`` is exposed to Claude Code via
    ``--plugin-dir <bundle>``, with a plugin manifest written so the
    skills label as ``<agent>:<skill>``.

    This is the claude-native parity for the SDK executor's plugin
    wiring. It fails if a deployed agent's bundled skills never reach the
    real ``claude`` CLI (the gap before this change — native ignores the
    harness ``tools``/skill plumbing, so ``--plugin-dir`` is the only
    surface). ``skills_filter`` defaults to ``"all"``, so host skills use
    the CLI's default sources and no ``--setting-sources`` is emitted.
    """
    bundle = tmp_path / "bundle"
    (bundle / "skills" / "authoring").mkdir(parents=True)
    (bundle / "skills" / "authoring" / "SKILL.md").write_text("# authoring\n")

    args = augment_claude_args(
        (),
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
        bundle_dir=bundle,
        agent_name="researcher",
    )

    assert "--plugin-dir" in args
    # The plugin path is the bundle root (Claude discovers
    # <bundle>/skills/<dir>/SKILL.md under the plugin convention).
    assert args[args.index("--plugin-dir") + 1] == str(bundle)
    # "all" → host skills via the CLI default; no explicit override.
    assert "--setting-sources" not in args
    # The manifest gives the plugin a stable name for clean skill labels.
    manifest = bundle / ".claude-plugin" / "plugin.json"
    assert manifest.exists()
    assert json.loads(manifest.read_text())["name"] == "researcher"
    # The skill args are appended alongside the MCP/hook injection, not in
    # place of it — both must reach the final launch command.
    assert "--mcp-config" in args


def test_augment_claude_args_omits_permission_hook_without_omnigent_server(
    tmp_path: Path,
) -> None:
    """
    No ``PermissionRequest`` hook is registered when the wrapper has
    no Omnigent server URL to point Claude at.

    This guards the default path: a call site that forgets to plumb
    the Omnigent server URL must NOT silently fall through to Claude's TUI
    prompt for every tool — but it also must not register an HTTP hook
    against an undefined URL. The expected behaviour is "no hook at
    all", which means Claude uses its built-in permission flow.
    """
    args = augment_claude_args(
        (),
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
    )
    settings = _load_invocation_settings(args)
    assert "PermissionRequest" not in settings["hooks"]


def test_augment_claude_args_registers_permission_command_hook(
    tmp_path: Path,
) -> None:
    """
    Passing ``ap_server_url`` registers Claude's
    ``PermissionRequest`` hook as a command hook that resolves the
    active Omnigent session at hook time.

    If this regresses, Claude Code's built-in TUI permission prompt
    appears every time the user is supposed to approve from the web
    UI instead — silently breaking the blocking-UI-hook contract.
    """
    args = augment_claude_args(
        (),
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
        ap_server_url="http://127.0.0.1:8787/",
        ap_auth_headers={"Authorization": "Bearer xyz"},
    )
    settings = _load_invocation_settings(args)
    permission = settings["hooks"]["PermissionRequest"]
    assert len(permission) == 1
    hooks = permission[0]["hooks"]
    assert len(hooks) == 1
    hook = hooks[0]
    assert hook["type"] == "command"
    # The command hook must carry a day-long timeout. Claude Code's
    # default command-hook timeout (~60s) would otherwise kill the
    # hook subprocess before the user answers the permission prompt in
    # the web UI, flipping the card to "Resolved elsewhere" while the
    # terminal prompt is still open. A failure here (missing key or a
    # short value) means that premature auto-resolve has regressed.
    assert hook["timeout"] == 86400
    assert "omnigent.harnesses.claude_native.hook permission-request" in hook["command"]
    assert "--bridge-dir" in hook["command"]
    assert "Bearer xyz" not in hook["command"]
    permission_config = json.loads((tmp_path / "permission_hook.json").read_text(encoding="utf-8"))
    assert permission_config["ap_server_url"] == "http://127.0.0.1:8787/"
    assert permission_config["ap_auth_headers"] == {"Authorization": "Bearer xyz"}
    session_start_command = settings["hooks"]["SessionStart"][0]["hooks"][0]["command"]
    assert "--conversation-url" not in session_start_command
    assert "conv_abc" not in session_start_command
    assert "companyAnnouncements" not in settings
    # statusLine is now intentionally injected (it's the only place
    # Claude Code surfaces ``context_window`` on stdin); ensure it
    # captures to the raw file our forwarder normalizes.
    assert "context_raw.json" in settings["statusLine"]["command"]


def test_augment_claude_args_registers_user_prompt_submit_policy_hook(
    tmp_path: Path,
) -> None:
    """
    Passing ``ap_server_url`` wires the evaluate-policy hook onto
    ``UserPromptSubmit`` alongside the transcript forwarder's status hook.

    For native sessions the server-level ``_evaluate_input_policy`` skips
    message events, so this hook is the sole REQUEST-phase gate (covering
    both web-UI-injected and direct-terminal prompts). If it regressed,
    native prompts would reach the model with no request-phase policy. The
    forwarder's own UserPromptSubmit hook (status → running) must survive,
    so the policy hook is appended, not substituted.
    """
    args = augment_claude_args(
        (),
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
        ap_server_url="http://127.0.0.1:8787/",
        ap_auth_headers={"Authorization": "Bearer xyz"},
    )
    settings = _load_invocation_settings(args)
    entries = settings["hooks"]["UserPromptSubmit"]
    commands = [h["command"] for entry in entries for h in entry["hooks"]]
    # The forwarder status hook stays; the policy hook is appended.
    assert any("evaluate-policy" in command for command in commands), (
        f"UserPromptSubmit must carry the evaluate-policy hook; got {commands!r}."
    )
    assert any("evaluate-policy" not in command for command in commands), (
        "The transcript forwarder's UserPromptSubmit hook must not be replaced."
    )


def test_augment_claude_args_registers_policy_hook_for_failed_tool_calls(
    tmp_path: Path,
) -> None:
    """
    Failed tool calls reach TOOL_RESULT policies through PostToolUseFailure.

    Claude Code fires PostToolUseFailure instead of PostToolUse when a tool
    fails, so result policies such as ``detect_thrashing`` need a catch-all
    evaluate-policy hook there too. The hook stays gated on a server URL.
    """
    settings = _load_invocation_settings(
        augment_claude_args((), bridge_dir=tmp_path, ap_server_url="http://127.0.0.1:8787")
    )
    entries = settings["hooks"].get("PostToolUseFailure", [])
    assert ["matcher" in entry for entry in entries] == [False]
    assert "evaluate-policy" in entries[0]["hooks"][0]["command"]

    ungoverned = _load_invocation_settings(augment_claude_args((), bridge_dir=tmp_path))
    assert "PostToolUseFailure" not in ungoverned["hooks"]


def test_augment_claude_args_omits_user_prompt_submit_policy_hook_without_server(
    tmp_path: Path,
) -> None:
    """
    Without ``ap_server_url`` the UserPromptSubmit policy hook is not wired.

    Policy hooks only make sense when an Omnigent server is configured to
    evaluate against; the forwarder's status hook still registers, but no
    evaluate-policy command should appear (mirrors PreToolUse/PostToolUse,
    which are also gated behind ``ap_server_url``).
    """
    args = augment_claude_args(
        (),
        bridge_dir=tmp_path,
        python_executable="/venv/bin/python",
    )
    settings = _load_invocation_settings(args)
    entries = settings["hooks"]["UserPromptSubmit"]
    commands = [h["command"] for entry in entries for h in entry["hooks"]]
    assert all("evaluate-policy" not in command for command in commands)


@pytest.mark.parametrize("diagnostics_enabled", [False, True], ids=["disabled", "enabled"])
def test_mcp_server_initialize_omits_blocked_channel_capability(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subprocess_bridge_root: Path,
    diagnostics_enabled: bool,
) -> None:
    """
    The MCP server does not advertise the org-blocked Channels capability.

    This fails if a future change re-enables Claude Channels: Claude
    Code would refuse to start with that capability advertised under
    org policy, breaking the native wrapper.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT",
        subprocess_bridge_root.parent.parent,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", subprocess_bridge_root
    )
    bridge_dir = prepare_bridge_dir("conv_abc", workspace=tmp_path)
    data_dir = tmp_path / "data"
    log_dir = data_dir / "logs" / "mcp-bridge"
    import_guard = textwrap.dedent("""\
        import os
        import runpy
        import sys
        from pathlib import Path

        def check_import(event, args):
            if event == "import" and args[0] == "omnigent.harnesses.claude_native.bridge":
                paths = list(Path(os.environ["OMNIGENT_DATA_DIR"]).glob("logs/mcp-bridge/*.log"))
                if os.environ["OMNIGENT_HARNESS_STDERR_ENABLED"] == "1":
                    assert len(paths) == 1
                    phases = [
                        line.split("phase=")[1] for line in paths[0].read_text().splitlines()
                    ]
                    assert phases == ["process_start"], phases
                else:
                    assert not paths

        sys.addaudithook(check_import)
        runpy.run_module("omnigent.harnesses.codex_native.mcp_bridge", run_name="__main__")
        """)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-P",
            "-c",
            import_guard,
            "serve-mcp",
            "--bridge-dir",
            str(bridge_dir),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        env={
            **os.environ,
            "PYTHONPATH": str(Path(__file__).resolve().parents[3]),
            "OMNIGENT_DATA_DIR": str(data_dir),
            "OMNIGENT_HARNESS_STDERR_ENABLED": str(int(diagnostics_enabled)),
        },
    )
    try:
        assert proc.stdin is not None
        assert proc.stdout is not None
        write_json_line(
            proc.stdin,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        initialize = read_json_line(proc.stdout, timeout_s=5.0)
        assert initialize["jsonrpc"] == "2.0"
        assert initialize["id"] == 1
        capabilities = initialize["result"]["capabilities"]
        # Tools/list_changed is still needed for the active-turn relay.
        assert capabilities["tools"] == {"listChanged": True}
        # The experimental Claude/channel capability must NOT appear:
        # advertising it triggers org-policy refusal in Claude Code.
        assert "experimental" not in capabilities or "claude/channel" not in capabilities.get(
            "experimental", {}
        )
        write_json_line(proc.stdin, {"jsonrpc": "2.0", "method": "notifications/initialized"})
        write_json_line(proc.stdin, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        tools = read_json_line(proc.stdout, timeout_s=5.0)
        assert tools == {"jsonrpc": "2.0", "id": 2, "result": {"tools": []}}
        proc.stdin.close()
        with pytest.raises(EOFError):
            read_json_line(proc.stdout, timeout_s=5.0)
        assert proc.wait(timeout=5.0) == 0
        assert proc.stderr is not None
        stderr = proc.stderr.read()
        paths = list(log_dir.glob("*.log"))
        if diagnostics_enabled:
            assert len(paths) == 1
            trace_text = paths[0].read_text()
            assert stderr == trace_text
            phases = [line.split("phase=")[1] for line in trace_text.splitlines()]
            assert phases[:4] == [
                "process_start",
                "imports_done",
                "configuration_read",
                "initialize_received",
            ]
            assert phases[-1] == "process_exit"
            assert len(phases) == len(set(phases)) == 9
            assert phases.index("initialize_received") < phases.index("initialize_answered")
            assert (
                phases.index("tools_list_received")
                < phases.index("tools_list_handler_returned")
                < phases.index("tools_list_served")
            )
        else:
            assert not paths
            assert stderr == ""
    finally:
        terminate_process(proc, timeout_s=5)


def test_write_tmux_target_persists_socket_and_target(tmp_path: Path) -> None:
    """
    The runner advertisement file is shaped so the harness can find it.

    This catches mismatches between runner-side writes and the
    harness-side ``inject_user_message`` reader, which would cause
    the web UI to time out with "tmux target not advertised yet".
    """
    bridge_dir = tmp_path / "bridge"
    before = time.time()

    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
        pid=12345,
    )
    after = time.time()

    payload = json.loads((bridge_dir / "tmux.json").read_text(encoding="utf-8"))
    assert payload["socket_path"] == "/tmp/example/tmux.sock"
    assert payload["tmux_target"] == "claude:0.0"
    assert payload["pid"] == 12345
    assert before <= payload["updated_at"] <= after


@pytest.mark.parametrize("content", ["\x07\x1b", "\n\n"], ids=["control-only", "newlines-only"])
def test_inject_user_message_rejects_a_message_with_nothing_to_paste(
    content: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Content that encodes to an empty paste is refused before any tmux write."""
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    captured: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=_composer_pane(), stderr="")
        captured.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)

    with pytest.raises(RuntimeError, match="no text to paste"):
        inject_user_message(bridge_dir, content=content)

    assert captured == [], f"Expected no tmux writes for an unpasteable message, got {captured}"


# Each send-keys first leaves copy mode in the same tmux call; without it,
# a pane the reader scrolled back hands the keys to tmux instead of Claude.
_LEAVE_COPY_MODE = ["copy-mode", "-q", "-t", "claude:0.0", ";"]


@pytest.mark.parametrize(
    "content,expected_payload",
    [
        # Plain single line: content bytes only; the submit Enter is a separate call.
        ("hello world", b"hello world"),
        # Multi-line: interior newline rides as CR inside the paste so
        # Claude's TUI keeps it as data instead of submitting per line.
        ("line one\nline two", b"line one\rline two"),
        # Exactly two line breaks stay two: a third CR tips Claude Code into
        # collapsing the paste to a "[Pasted text #N +3 lines]" placeholder.
        ("first line\n\nthird line", b"first line\r\rthird line"),
        # A trailing newline is dropped: it adds nothing before the submit Enter
        # and would be the third break that collapses the paste.
        ("first line\n\nthird line\n", b"first line\r\rthird line"),
        # Trailing "\" escapes an appended paste CR, not the submit Enter.
        ("deploy to prod\\", b"deploy to prod\\\r"),
        # A "\" the user already followed with a newline needs no extra CR.
        ("deploy to prod\\\n", b"deploy to prod\\\r"),
        # The guard looks at the encoded bytes: a dropped control byte after
        # the "\" still leaves it trailing.
        ("deploy to prod\\\x07", b"deploy to prod\\\r"),
        # CRLF line endings coalesce to a single CR (no doubled blank line).
        ("a\r\nb", b"a\rb"),
        # A stray ESC in the content is dropped so it can't prematurely
        # close the bracketed-paste sequence on Claude's side.
        ("a\x1bb", b"ab"),
        # Large payload (a PR diff in a sub-agent dispatch). Must ride the
        # load-buffer file — per-byte send-keys argv tripped tmux's ~16KB
        # client→server command cap with "command too long".
        ("x" * 100_000, b"x" * 100_000),
    ],
    ids=[
        "plain",
        "multiline",
        "two-line-breaks",
        "trailing-newline",
        "trailing-backslash",
        "backslash-then-newline",
        "backslash-then-dropped-control",
        "crlf",
        "embedded-esc",
        "large",
    ],
)
def test_inject_user_message_pastes_content_then_submits(
    content: str,
    expected_payload: bytes,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Every message is delivered as one bracketed paste, then a separate Enter.

    The paste goes via ``load-buffer`` (from a temp file, so size is
    unbounded — tmux caps a single command at ~16KB, which a PR-diff
    dispatch exceeded as "command too long") then ``paste-buffer -p``,
    with interior newlines encoded as CR so Claude Code's TUI keeps
    multi-line input as a single editable block instead of submitting on
    each newline (anthropics/claude-code#52126). Fails if the harness
    regresses to send-keys argv delivery, drops the trailing Enter, or
    stops clearing the stale buffer.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    captured: list[list[str]] = []
    loaded_payloads: list[bytes] = []
    # Simulates Claude Code's input-box state machine: empty before the
    # paste, draft (collapsed-paste placeholder) after the paste, empty
    # again once Enter submits. The paste-committed and submit-verified
    # gates both poll capture-pane, so a static pane would either stall
    # the paste gate (draft never appears) or fail verification.
    tui = {"pane": _composer_pane()}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Record tmux calls; simulate the TUI's input-box state.

        ``capture-pane`` calls (the readiness / paste-committed /
        submit-verified polls) return the current simulated pane and
        are not recorded — the assertions below count only the
        delivery invocations. ``load-buffer`` calls read the temp
        file's bytes at call time (the harness unlinks it after the
        paste, so asserting later would race the cleanup).
        ``paste-buffer`` puts the draft into the simulated input box;
        ``Enter`` clears it (submit).

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (capture_output, text, etc.).
        :returns: A fake CompletedProcess with rc=0.
        """
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "load-buffer" in cmd:
            loaded_payloads.append(Path(cmd[-1]).read_bytes())
        if "paste-buffer" in cmd:
            tui["pane"] = _composer_pane("[Pasted text #1 +2 lines]")
        if cmd[-1] == "Enter":
            tui["pane"] = _composer_pane()
        captured.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message(bridge_dir, content=content)

    # Refocus, clear the composer, paste, and submit in order.
    assert len(captured) == 5, f"Expected 5 tmux calls, got {len(captured)}."
    refocus, clear, load, paste, submit = captured
    assert refocus[-4:] == ["send-keys", "-t", "claude:0.0", "Space"]
    assert clear[3:8] == _LEAVE_COPY_MODE
    assert clear[-4:] == ["-l", "-t", "claude:0.0", _CLEAR_ONE_ROW_COMPOSER]
    # An extra CR collapses a two-break message into a placeholder; a newline
    # left as \n (not CR) is the anthropics/claude-code#52126 collapse.
    assert loaded_payloads == [expected_payload]
    assert load[:6] == [
        "tmux",
        "-S",
        "/tmp/example/tmux.sock",
        "load-buffer",
        "-b",
        "omnigent-paste",
    ]
    # -p (bracketed-paste markers) dropped = newlines submit per-line in
    # the TUI; -d dropped = stale buffer copies accumulate server-side.
    assert paste == [
        "tmux",
        "-S",
        "/tmp/example/tmux.sock",
        "paste-buffer",
        "-p",
        "-d",
        "-b",
        "omnigent-paste",
        "-t",
        "claude:0.0",
    ]
    assert submit == [
        "tmux",
        "-S",
        "/tmp/example/tmux.sock",
        *_LEAVE_COPY_MODE,
        "send-keys",
        "-t",
        "claude:0.0",
        "Enter",
    ]
    assert not list(bridge_dir.glob("paste_*.bin"))


@pytest.mark.parametrize("failure_phase", ["write", "close"])
def test_paste_file_is_removed_when_payload_write_fails(
    failure_phase: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A failed write or buffered close must not leave the prompt on disk."""
    original_temporary_file = tempfile.NamedTemporaryFile
    failure = OSError(errno.ENOSPC, "synthetic disk full")
    created_paths: list[Path] = []

    @contextmanager
    def failing_temporary_file(**kwargs: Any) -> Iterator[Any]:
        with original_temporary_file(**kwargs) as paste_file:
            created_paths.append(Path(paste_file.name))
            if failure_phase == "write":

                def partial_write(payload: bytes) -> None:
                    paste_file.file.write(payload[:3])
                    paste_file.file.flush()
                    raise failure

                monkeypatch.setattr(paste_file, "write", partial_write)
            yield paste_file
        if failure_phase == "close":
            raise failure

    run_tmux = Mock()
    monkeypatch.setattr(
        claude_native_bridge.tempfile, "NamedTemporaryFile", failing_temporary_file
    )
    monkeypatch.setattr(claude_native_bridge, "has_pending_user_prompt", lambda _bridge_dir: False)
    monkeypatch.setattr(claude_native_bridge, "_clear_composer", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(claude_native_bridge, "_run_tmux", run_tmux)

    with pytest.raises(OSError) as caught:
        claude_native_bridge._paste_and_submit(
            tmp_path, "synthetic.sock", "claude:0.0", text="synthetic prompt", needle="synthetic"
        )

    assert caught.value is failure
    assert len(created_paths) == 1
    assert not created_paths[0].exists()
    run_tmux.assert_not_called()


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("plain text", "plain text"),
        ("/help", " /help"),
        ("/exit", " /exit"),
        ("/quit now", " /quit now"),
        ("  /help", "   /help"),
        # Panels that write no transcript record, so their delivery is never confirmed.
        ("/clear", "/clear"),
        ("/compact", "/compact"),
        ("/model sonnet-4", "/model sonnet-4"),
        ("/effort high", "/effort high"),
        ("/ultrareview", "/ultrareview"),
        ("/branch", "/branch"),
        ("/fork", "/fork"),
        ("/my-skill some args", "/my-skill some args"),
    ],
)
def test_escape_unsupported_slash_command(content: str, expected: str) -> None:
    """
    Dropped Claude Code commands are escaped so they become plain text;
    supported commands and skills are left untouched.
    """
    assert _escape_unsupported_slash_command(content) == expected


@pytest.mark.parametrize("content", ["/help", "/exit now", "/not-a-real-skill hello"])
def test_escaped_slash_command_survives_invisible_character_removal(content: str) -> None:
    """
    Claude Code drops invisible characters from a draft before it parses a
    command, so the escaped text must still not lead with ``/`` after that.
    Its transcript echo must also still match the queued message once
    leading whitespace is ignored.
    """
    escaped = _escape_slash_command_text(content)
    visible = "".join(ch for ch in escaped if unicodedata.category(ch) != "Cf")
    assert not visible.startswith("/")
    assert escaped.lstrip() == content


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("/login", True),
        ("  /login", True),
        ("/logout", True),
        ("/login --claudeai", True),
        ("plain text", False),
        ("/clear", False),
        ("/loginsomething", False),
        ("please run /login", False),
    ],
)
def test_is_auth_slash_command(content: str, expected: bool) -> None:
    """
    Only a leading ``/login`` / ``/logout`` is an auth command.

    A bare mention mid-sentence is ordinary prose and must still reach
    Claude Code — the caller short-circuits the whole turn on a True.
    """
    assert is_auth_slash_command(content) is expected


def test_inject_user_message_escapes_unsupported_slash_command_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Unsupported slash commands land in the tmux buffer with a leading
    space so Claude Code treats them as user text.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    loaded_payloads: list[bytes] = []
    tui = {"pane": _composer_pane()}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Record buffer payloads and simulate a ready TUI.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess with rc=0.
        """
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "load-buffer" in cmd:
            loaded_payloads.append(Path(cmd[-1]).read_bytes())
        if "paste-buffer" in cmd:
            tui["pane"] = _composer_pane("[Pasted text #1 +2 lines]")
        if cmd[-1] == "Enter":
            tui["pane"] = _composer_pane()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)

    inject_user_message(bridge_dir, content="/help")
    assert loaded_payloads[0].startswith(b" /help")

    inject_user_message(bridge_dir, content="/clear")
    assert loaded_payloads[1].startswith(b"/clear")


def _rejection_pane(name: str, draft: str = "") -> str:
    """
    Render a pane where Claude Code has rejected an unknown command.

    Mirrors the real TUI output: the rejection prints as its own
    bullet-led transcript line above the (now empty) composer.

    :param name: The rejected command name without the slash.
    :param draft: Text sitting in the composer; empty means idle.
    :returns: The pane text.
    """
    return f"""\
● Unknown command: /{name}
──────────────────────────────
❯ {draft}
──────────────────────────────
  ? for shortcuts
"""


def _pasted_draft(pastes: list[bytes]) -> str:
    """
    Render the composer draft Claude Code shows for *pastes*, in order.

    A paste with three or more line breaks, or a long one, collapses into a
    ``[Pasted text #N +X lines]`` placeholder; any other shows as typed.

    :param pastes: Paste payloads, e.g. ``[b"/setup-project ", b"a\\rb\\rc\\rd"]``.
    :returns: The draft, e.g. ``"/setup-project [Pasted text #1 +3 lines]"``.
    """
    shown = []
    collapsed = 0
    for paste in pastes:
        line_breaks = paste.count(b"\r")
        if line_breaks >= 3 or len(paste) > 1_000:
            collapsed += 1
            shown.append(f"[Pasted text #{collapsed} +{line_breaks} lines]")
        else:
            shown.append(paste.decode().replace("\r", "\n  "))
    return "".join(shown)


def _submitted(timeline: list[tuple[str, str]]) -> list[str]:
    """
    Return what each Enter in *timeline* submitted, in order.

    :param timeline: Events from :func:`_run_unknown_command_injection`.
    :returns: The submitted texts, e.g. ``["/my-skill do it"]``.
    """
    return [text for event, text in timeline if event == "enter"]


def _run_unknown_command_injection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    content: str,
    reject_name: str | None,
    render_lag: int = 0,
    unrendered: bytes | None = None,
    timeline: list[tuple[str, str]] | None = None,
) -> list[bytes]:
    """
    Drive ``inject_user_message`` against a fake TUI, optionally rejecting.

    The fake pane shows each paste in the composer (see :func:`_pasted_draft`);
    on Enter it either starts a turn silently (``reject_name=None`` — a
    recognized skill) or prints the "Unknown command" rejection line the
    way Claude Code does for a name it cannot resolve.

    :param tmp_path: Test temp dir for the bridge directory.
    :param monkeypatch: Pytest monkeypatch for subprocess + timeouts.
    :param content: User text to inject.
    :param reject_name: Command name the fake TUI rejects, or ``None``.
    :param render_lag: Pane captures a paste stays unrendered for, e.g. ``3``.
    :param unrendered: A paste payload that never shows, e.g. ``b"/my-skill "``.
    :param timeline: Receives ``("load", payload)``, ``("shown", draft)``,
        ``("clear", "")`` (of a box holding pastes) and ``("enter", submitted)``
        events in order, when given.
    :returns: The byte payloads delivered via ``load-buffer``, in order.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    # Keep the rejection watch fast: it polls the pane, which the fake
    # answers instantly, so a short timeout keeps the no-rejection case
    # from sleeping out the full production window.
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._UNKNOWN_COMMAND_WATCH_TIMEOUT_S", 0.5
    )

    loaded_payloads: list[bytes] = []
    events = timeline if timeline is not None else []
    tui: dict[str, Any] = {"pane": _composer_pane(), "submits": 0, "pastes": [], "lag": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Record buffer payloads and simulate accept/reject on submit.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess with rc=0.
        """
        del kwargs
        if "capture-pane" in cmd:
            if tui["lag"] > 0:
                tui["lag"] -= 1
                if tui["lag"] == 0:
                    tui["pane"] = _composer_pane(_pasted_draft(tui["pastes"]))
                    events.append(("shown", _pasted_draft(tui["pastes"])))
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "load-buffer" in cmd:
            loaded_payloads.append(Path(cmd[-1]).read_bytes())
            events.append(("load", loaded_payloads[-1].decode()))
        if "paste-buffer" in cmd:
            tui["pastes"].append(loaded_payloads[-1])
            tui["lag"] = 0 if loaded_payloads[-1] == unrendered else render_lag + 1
        if cmd[-1] == _CLEAR_ONE_ROW_COMPOSER and tui["pastes"]:
            events.append(("clear", ""))
            tui["pastes"] = []
            tui["pane"] = _composer_pane()
        if cmd[-1] == "Enter":
            events.append(("enter", b"".join(tui["pastes"]).decode()))
            tui["submits"] += 1
            tui["pastes"] = []
            tui["lag"] = 0
            if reject_name is not None and tui["submits"] == 1:
                tui["pane"] = _rejection_pane(reject_name)
            else:
                tui["pane"] = _composer_pane()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message(bridge_dir, content=content)
    return loaded_payloads


def test_unknown_command_rejection_redelivers_escaped(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A message rejected as "Unknown command" is re-delivered escaped.

    Claude Code drops a message whose leading ``/name`` it does not
    recognize without ever calling the model — the message would be
    silently swallowed. The bridge must watch for the rejection and paste
    the message again with the space escape so it reaches the model
    as plain user text.
    """
    timeline: list[tuple[str, str]] = []
    payloads = _run_unknown_command_injection(
        tmp_path,
        monkeypatch,
        content="/not-a-real-skill hello world",
        reject_name="not-a-real-skill",
        timeline=timeline,
    )
    # The command and its arguments, then the whole message escaped in one paste.
    assert payloads == [
        b"/not-a-real-skill ",
        b"hello world",
        b" /not-a-real-skill hello world",
    ]
    assert _submitted(timeline) == [
        "/not-a-real-skill hello world",
        " /not-a-real-skill hello world",
    ]


@pytest.mark.parametrize(
    ("content", "pasted"),
    [
        ("/my-real-skill do the thing", [b"/my-real-skill ", b"do the thing"]),
        # An argument found in the command's own name doesn't mark the draft as complete.
        ("/my-real-skill e", [b"/my-real-skill ", b"e"]),
        # A project brief after the command keeps every line, each break as the CR a paste carries.
        (
            "/setup-project Triage support escalations.\nAsk me for the repos.",
            [b"/setup-project ", b"Triage support escalations.\rAsk me for the repos."],
        ),
        # Briefs that collapse into a placeholder, by their line breaks or their length.
        (
            "/setup-project Triage\nfile\nassign\nreport",
            [b"/setup-project ", b"Triage\rfile\rassign\rreport"],
        ),
        ("/setup-project " + "x" * 2_000, [b"/setup-project ", b"x" * 2_000]),
        # A brief on the line under the command still follows one space.
        ("/setup-project\nTriage escalations.", [b"/setup-project ", b"Triage escalations."]),
        # A last line found in the command's name doesn't mark the draft as complete either.
        ("/setup-project fix it\nsetup-project", [b"/setup-project ", b"fix it\rsetup-project"]),
    ],
    ids=[
        "short",
        "letter-in-name",
        "two-lines",
        "many-lines",
        "long-line",
        "brief-below-command",
        "last-line-in-name",
    ],
)
def test_an_accepted_skill_runs_once_its_arguments_pasted_after_its_name(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: str,
    pasted: list[bytes],
) -> None:
    """
    A skill command runs once, with its arguments pasted after its ``/name `` renders.

    Pasted with the command, arguments that collapse into a placeholder take
    it along as plain text, so the skill never runs. A real skill prints no
    rejection, so the watch lapses without re-delivery, which would run it twice.
    """
    timeline: list[tuple[str, str]] = []
    payloads = _run_unknown_command_injection(
        tmp_path,
        monkeypatch,
        content=content,
        reject_name=None,
        render_lag=2,
        timeline=timeline,
    )
    assert payloads == pasted
    # The arguments wait for the slow-rendering command, and Enter waits for both.
    command, arguments = (paste.decode() for paste in pasted)
    assert timeline == [
        ("load", command),
        ("shown", command),
        ("load", arguments),
        ("shown", _pasted_draft(pasted)),
        ("enter", command + arguments),
    ]


@pytest.mark.parametrize(
    ("unrendered", "before_clear"),
    [
        (b"/setup-project ", [("load", "/setup-project ")]),
        (
            b"Triage escalations.",
            [
                ("load", "/setup-project "),
                ("shown", "/setup-project "),
                ("load", "Triage escalations."),
            ],
        ),
    ],
    ids=["command-never-shows", "arguments-never-show"],
)
def test_a_split_paste_that_never_shows_is_pasted_whole_after_the_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unrendered: bytes,
    before_clear: list[tuple[str, str]],
) -> None:
    """
    A ``/name `` or its arguments that never render end the wait with the paste budget.

    An older Claude Code or a stalled redraw may not show them. The box is
    cleared and the message pasted at once, as before the split, so the
    arguments never land in a box that may not hold the command, and a box
    holding only the command is never submitted without its arguments.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._PASTE_COMMIT_TIMEOUT_S", 0.3)
    timeline: list[tuple[str, str]] = []
    _run_unknown_command_injection(
        tmp_path,
        monkeypatch,
        content="/setup-project Triage escalations.",
        reject_name=None,
        unrendered=unrendered,
        timeline=timeline,
    )
    assert timeline == [
        *before_clear,
        ("clear", ""),
        ("load", "/setup-project Triage escalations."),
        ("shown", "/setup-project Triage escalations."),
        ("enter", "/setup-project Triage escalations."),
    ]


@pytest.mark.parametrize(
    ("content", "pasted"),
    [
        ("first\nsecond\nthird\nfourth", b"first\rsecond\rthird\rfourth"),
        # Built-ins keep one paste: /model is allowed, /help is escaped to plain text.
        ("/model claude-opus-5-5", b"/model claude-opus-5-5"),
        ("/help me\nwith\nthis\nplease", b" /help me\rwith\rthis\rplease"),
        # A skill with nothing after its name has nothing to collapse.
        ("/my-real-skill", b"/my-real-skill"),
    ],
    ids=["plain-multiline", "allowed-built-in", "dropped-built-in", "skill-without-args"],
)
def test_plain_messages_and_built_ins_are_pasted_at_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: str,
    pasted: bytes,
) -> None:
    """Only a skill command with arguments is split; everything else is still one paste."""
    timeline: list[tuple[str, str]] = []
    payloads = _run_unknown_command_injection(
        tmp_path,
        monkeypatch,
        content=content,
        reject_name=None,
        timeline=timeline,
    )
    assert payloads == [pasted]
    assert _submitted(timeline) == [pasted.decode()]


@pytest.mark.parametrize(
    ("text", "parts"),
    [
        ("/setup-project Triage\nescalations", ("/setup-project ", "Triage\nescalations")),
        ("/setup-project\n\n  Triage", ("/setup-project ", "Triage")),
        ("/setup-project", None),
        ("/setup-project  \n", None),
        # A control character alone is dropped from the paste, leaving no arguments.
        ("/setup-project \x07", None),
        ("/model claude-opus-5-5", None),
        ("/help me", None),
        # Claude Code reads a command after leading whitespace as plain text.
        (" /setup-project Triage", None),
        ("Triage /setup-project", None),
    ],
)
def test_skill_command_paste_parts(text: str, parts: tuple[str, str] | None) -> None:
    """Only a guessed skill command with arguments splits, at the whitespace after its name."""
    assert claude_native_bridge._skill_command_paste_parts(text) == parts


def test_plain_text_skips_the_rejection_watch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A message with no leading slash command never watches for a rejection.

    The watch costs up to the full timeout when no rejection prints, so
    ordinary messages must skip it entirely (no second paste either).
    """
    payloads = _run_unknown_command_injection(
        tmp_path,
        monkeypatch,
        content="just a normal message",
        reject_name=None,
    )
    assert len(payloads) == 1


def test_stale_rejection_in_scrollback_does_not_trigger_redelivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A rejection of the same name already in scrollback is not "fresh".

    The watch counts rejection lines against a pre-submit baseline; a
    stale line from an earlier message keeps the count flat, so an
    accepted skill re-sent after an earlier typo must not be re-delivered
    escaped (which would duplicate the message).
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._UNKNOWN_COMMAND_WATCH_TIMEOUT_S", 0.5
    )
    stale = "● Unknown command: /my-skill\n"

    loaded_payloads: list[bytes] = []
    submitted: list[bytes] = []
    tui: dict[str, Any] = {"pane": stale + _composer_pane(), "draft": b""}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Serve a pane whose scrollback already carries the rejection.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess with rc=0.
        """
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "load-buffer" in cmd:
            loaded_payloads.append(Path(cmd[-1]).read_bytes())
        if "paste-buffer" in cmd:
            tui["draft"] += loaded_payloads[-1]
            tui["pane"] = stale + _composer_pane("[Pasted text #1 +2 lines]")
        if cmd[-1] == "Enter":
            # Accepted this time: the stale rejection stays, no new one.
            submitted.append(tui["draft"])
            tui["draft"] = b""
            tui["pane"] = stale + _composer_pane()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message(bridge_dir, content="/my-skill retry after typo fix")
    # A stale rejection must not trigger an escaped re-delivery.
    assert loaded_payloads == [b"/my-skill ", b"retry after typo fix"]
    assert submitted == [b"/my-skill retry after typo fix"]


def test_rejection_line_matching_ignores_message_echo() -> None:
    """
    The rejection matcher counts rejections, not echoed composer text.

    A user message *containing* the words "Unknown command: /x" renders
    on a composer row (behind the prompt glyph) and must not count. The
    TUI also reflows the rejection at the pane width — "Unknown command:"
    and the name can land on separate lines — so a wrapped rejection must
    still count.
    """
    counter = claude_native_bridge._count_unknown_command_rejections
    needle = "Unknown command: /x"
    assert counter("● Unknown command: /x\n❯ \n", needle) == 1
    # Echoed in the composer draft — not a rejection line.
    assert counter("❯ say Unknown command: /x\n", needle) == 0
    assert counter("● Unknown command: /x\n● Unknown command: /x\n", needle) == 2
    # Narrow pane: the TUI wraps the name onto its own line.
    wrapped = "● Unknown command:\n  /x\n❯ \n"
    assert counter(wrapped, needle) == 1
    long_needle = "Unknown command: /definitely-not-a-real-command"
    long_wrapped = "● Unknown command:\n  /definitely-not-a-real-command\n❯ \n"
    assert counter(long_wrapped, long_needle) == 1


def test_inject_user_message_raises_when_tmux_target_never_published(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The injection helper fails loud when the runner has not written tmux.json.

    Failing silently would let the Omnigent turn complete with no user
    message ever reaching Claude — the executor needs the
    RuntimeError so it can surface an ExecutorError.
    """
    with pytest.raises(RuntimeError, match="tmux target is not advertised"):
        inject_user_message(tmp_path / "bridge", content="hi", timeout_s=0.0)


def test_inject_user_message_raises_on_tmux_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Non-zero tmux exit propagates as a RuntimeError with stderr context.

    Without this, a broken tmux socket (server died, permission
    issue) would be reported to the web UI as a successful turn
    with no Claude response.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Pass the readiness gate, then fail the send-keys call.

        ``capture-pane`` returns a ready pane (rc=0) so the test
        exercises the send-keys failure path specifically, not the
        readiness timeout. All other tmux calls return rc=1 to
        simulate a dead tmux server.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: A fake CompletedProcess (rc=0 for capture-pane,
            rc=1 otherwise).
        """
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=_composer_pane(), stderr="")
        return SimpleNamespace(
            returncode=1,
            stdout="",
            stderr="no server running on /tmp/example/tmux.sock",
        )

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="no server running"):
        inject_user_message(bridge_dir, content="hi")


def test_inject_user_message_waits_for_claude_prompt_before_typing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Injection polls for Claude's prompt before sending any keystrokes.

    On a freshly-created session ``tmux.json`` is advertised before
    Claude Code's input box mounts. If we typed immediately the first
    message would be dropped into the still-booting TUI. This pins that
    no send-keys is issued until ``capture-pane`` shows the prompt
    glyph, and that injection proceeds once it does.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    send_keys: list[list[str]] = []
    # Prompt is absent for the first two polls (TUI still booting),
    # then renders. A wrong gate would send keys during the empty
    # polls; a correct gate waits for the third capture. After boot the
    # fake behaves like the live input box: the paste deposits the
    # draft, Enter clears it (so the submit-verification gate passes).
    boot_panes = ["", "", _composer_pane()]
    capture_calls = {"n": 0}
    tui = {"pane": _composer_pane()}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Serve a not-ready-then-ready pane; record send-keys calls.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns the next
            boot pane until the prompt renders, then the simulated
            input-box state; send-keys returns rc=0.
        """
        del kwargs
        if "capture-pane" in cmd:
            idx = min(capture_calls["n"], len(boot_panes) - 1)
            capture_calls["n"] += 1
            # No keystrokes may have been sent before the prompt shows.
            if boot_panes[idx] == "":
                assert send_keys == [], "typed before Claude prompt rendered"
                return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = _composer_pane("hello")
        if cmd[-1] == "Enter":
            tui["pane"] = _composer_pane()
        send_keys.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message(bridge_dir, content="hello")

    # Gate polled until the third capture (prompt present), then the
    # four delivery calls (composer clear, load-buffer, paste-buffer, Enter)
    # fired.
    assert capture_calls["n"] >= 3, (
        f"Expected >=3 capture-pane polls before the prompt rendered, got {capture_calls['n']}."
    )
    assert len(send_keys) == 5, f"Expected 5 tmux calls, got {len(send_keys)}."
    refocus, clear, load, paste, submit = send_keys
    assert refocus[-1] == "Space"
    assert clear[-4:] == ["-l", "-t", "claude:0.0", _CLEAR_ONE_ROW_COMPOSER]
    # The paste fires after the gate via the buffer path. The exact
    # payload/flag assertions live in the dedicated paste test; here the
    # gate ordering is the claim.
    assert load[3] == "load-buffer"
    assert paste[3] == "paste-buffer"
    assert submit[-1] == "Enter"


def test_inject_user_message_raises_when_prompt_never_renders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Injection fails loud if Claude's prompt never renders (boot failed).

    Without this the turn would complete with the message dropped and
    the web UI stuck on "Working…". The RuntimeError surfaces as an
    ExecutorError instead. No keystrokes must be sent on this path.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    send_keys: list[list[str]] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Always report an empty (never-ready) pane, liveness unanswered.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns "" and the
            liveness probe answers without a ``#{pane_dead}`` flag, so the
            wait runs to the (shortened) slow-boot cap rather than being
            cut short by a pane the probe never affirmed dead.
        """
        del kwargs
        # Read-only queries (pane capture, liveness probe) are not
        # keystrokes — only writes must be absent on this path.
        if "capture-pane" in cmd or "display-message" in cmd:
            return SimpleNamespace(returncode=0, stdout="", stderr="")
        send_keys.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr(claude_native_bridge, "_TMUX_READY_SLOW_BOOT_TIMEOUT_S", 0.5)
    with pytest.raises(RuntimeError, match="did not become ready"):
        inject_user_message(bridge_dir, content="hi", timeout_s=0.3)
    assert send_keys == [], "no keystrokes should be sent when the prompt never renders"


def test_inject_user_message_ignores_prompt_glyph_in_scrollback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The readiness gate only trusts the prompt glyph in the pane tail.

    Claude echoes prior user input (which may contain ``❯``) into
    scrollback. If the gate matched anywhere in the pane it would
    falsely pass while the live input box is still booting. Here ``❯``
    appears only in an early line, with later non-empty lines lacking
    it, so the gate must NOT treat the pane as ready.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "time", _VirtualClock())
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    # `❯` only on an early line; the last several non-empty lines (the
    # tail the gate scans) do not contain it.
    scrollback = "\n".join(
        [
            "❯ old prompt echo",
            "output line 1",
            "output line 2",
            "output line 3",
            "output line 4",
            "output line 5",
        ]
    )

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Return a pane with the glyph only in scrollback.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns the
            scrollback pane.
        """
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=scrollback, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="did not become ready"):
        inject_user_message(bridge_dir, content="hi", timeout_s=0.3)


@pytest.mark.parametrize("submit_capture", ["ready", "empty", "whitespace", "failed"])
@pytest.mark.parametrize("accept_first", [False, True], ids=["swallowed", "accepted"])
def test_inject_user_message_verifies_submit_after_transient_capture_loss(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    submit_capture: str,
    accept_first: bool,
) -> None:
    """
    Capture loss cannot confirm a submit or cause a blind retry.

    If the first Enter is swallowed by Claude's paste burst, a readable
    draft must return before another Enter. If it was accepted, capture
    recovery shows the empty input box and no second Enter is sent.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    # Shrink the polling cadence so the retry happens in milliseconds —
    # the production defaults (1s retry spacing) would make this test slow.
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._CLAUDE_READY_POLL_INTERVAL_S", 0.01
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._SUBMIT_RETRY_INTERVAL_S", 0.02)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._PASTE_SETTLE_S", 0.0)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    enters: list[list[str]] = []
    # The first Enter may be swallowed; a later Enter clears the draft.
    tui = {"pane": _composer_pane(), "missing_captures": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Simulate capture loss after a submit that may have been swallowed.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns the
            simulated input-box pane, other calls return rc=0.
        """
        del kwargs
        if "capture-pane" in cmd:
            if len(enters) == 1 and tui["missing_captures"] < 3:
                tui["missing_captures"] += 1
                if submit_capture != "ready":
                    assert len(enters) == 1, "an unreadable pane must not draw another Enter"
                    return SimpleNamespace(
                        returncode=1 if submit_capture == "failed" else 0,
                        stdout="  \n" if submit_capture == "whitespace" else "",
                        stderr="capture unavailable" if submit_capture == "failed" else "",
                    )
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = _composer_pane("fix the flaky test")
        if cmd[-1] == "Enter":
            enters.append(cmd)
            if accept_first or len(enters) > 1:
                tui["pane"] = _composer_pane()  # submitted — input box clears
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message(bridge_dir, content="fix the flaky test")

    assert len(enters) == (1 if accept_first else 2)


@pytest.mark.parametrize(
    "draft_rows",
    [
        pytest.param("  [Pasted text #1 +7 lines]\n", id="collapsed-placeholder"),
        pytest.param("  Task: ship the paste\n  submit fix and verify\n", id="wrapped-literal"),
        pytest.param("  Task: ship the pa\n  ste submit fix\n", id="wrapped-mid-word"),
    ],
)
def test_inject_user_message_retries_enter_for_a_draft_below_the_prompt_row(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    draft_rows: str,
) -> None:
    """
    A draft rendered under a blank ``❯`` is still verified and resubmitted.

    Claude Code can leave the prompt row blank and render the paste on the
    rows below it in the framed input box — collapsed to ``[Pasted text #1
    +N lines]`` or as literal text wrapped at the pane width, which can
    split the needle across rows. Reading only the ``❯`` row never sees
    that draft, so delivery sent one blind Enter and reported success; when
    the TUI swallowed it the first prompt of a sub-agent dispatch sat unsent
    until someone pressed Enter.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._CLAUDE_READY_POLL_INTERVAL_S", 0.01
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._SUBMIT_RETRY_INTERVAL_S", 0.02)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._PASTE_SETTLE_S", 0.0)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._PASTE_COMMIT_TIMEOUT_S", 0.2)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    pasted_pane = _composer_pane().replace("❯ \n", "❯\n" + draft_rows)
    tui = {"pane": _composer_pane(), "enters": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Simulate a TUI that renders the paste below ``❯`` and swallows the first Enter.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns the simulated pane.
        """
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = pasted_pane
        if cmd[-1] == "Enter":
            tui["enters"] += 1
            if tui["enters"] > 1:
                tui["pane"] = _composer_pane()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message(bridge_dir, content="Task: ship the paste submit fix and verify\n" * 8)

    assert tui["pane"] == _composer_pane(), "The draft was left unsent in the input box."
    assert tui["enters"] == 2


@pytest.mark.parametrize(
    "replay_captures,recovered_draft",
    [(8, ""), (25, ""), (8, "unfinished terminal edit")],
    ids=["composer-returned", "still-replaying", "nonempty-composer"],
)
def test_paste_into_a_resuming_tui_waits_for_the_composer_before_any_enter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    replay_captures: int,
    recovered_draft: str,
) -> None:
    """
    A paste that lands while a resumed TUI is still replaying must not be submitted blind.

    The first paste is dropped while replaying; the composer may return before
    the paste wait ends. Delivery pastes once more and presses Enter only after
    the draft is visible in the input box.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._CLAUDE_READY_POLL_INTERVAL_S", 0.01
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._SUBMIT_RETRY_INTERVAL_S", 0.02)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._PASTE_SETTLE_S", 0.0)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._PASTE_COMMIT_TIMEOUT_S", 0.2)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(claude_native_bridge, "time", _VirtualClock())
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    replay_pane = "Resuming the conversation from the transcript...\n"
    pasted_pane = _composer_pane().replace("❯ \n", "❯\n  [Pasted text #1 +7 lines]\n")
    tui: dict[str, Any] = {
        "pane": _composer_pane(),
        "replaying": False,
        "replay_captures": 0,
        "pastes": 0,
        "enter_saw_draft": [],
    }

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Simulate a TUI that drops the paste while replaying a resumed transcript.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns the simulated pane.
        """
        del kwargs
        if "capture-pane" in cmd:
            if tui["replaying"]:
                tui["replay_captures"] += 1
                if tui["replay_captures"] > replay_captures:
                    tui["replaying"] = False
                    tui["pane"] = _composer_pane(recovered_draft)
                else:
                    return SimpleNamespace(returncode=0, stdout=replay_pane, stderr="")
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pastes"] += 1
            if tui["pastes"] == 1:
                # The first paste is swallowed while the resumed TUI replays its transcript.
                tui["replaying"] = True
                tui["pane"] = replay_pane
            else:
                tui["pane"] = pasted_pane
        if cmd[-1] == "Enter":
            tui["enter_saw_draft"].append("[Pasted text" in tui["pane"])
            if "[Pasted text" in tui["pane"]:
                tui["pane"] = _composer_pane()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    if recovered_draft:
        monkeypatch.setattr(
            claude_native_bridge,
            "has_pending_user_prompt",
            lambda _bridge_dir: tui["pastes"] > 0 and not tui["replaying"],
        )
        with pytest.raises(claude_native_bridge.ClaudeUserPromptPending):
            inject_user_message(
                bridge_dir, content="Task: ship the paste submit fix and verify\n" * 8
            )
        assert tui["pastes"] == 1
        assert tui["enter_saw_draft"] == []
        assert tui["pane"] == _composer_pane(recovered_draft)
        return
    inject_user_message(bridge_dir, content="Task: ship the paste submit fix and verify\n" * 8)

    assert tui["enter_saw_draft"] == [True], (
        "An Enter was pressed while the composer was not showing the draft: "
        f"{tui['enter_saw_draft']}"
    )
    assert tui["pastes"] == 2, "The message should be pasted again once the composer is back."
    assert tui["pane"] == _composer_pane(), "The message was left unsent in the input box."


_SUBMITTED_ECHO = """\
❯ Task: ship the paste submit fix and verify
  Task: ship the paste submit fix and verify
"""


@pytest.mark.parametrize(
    "after_submit",
    [
        pytest.param(
            lambda: (
                _SUBMITTED_ECHO
                + _composer_pane().replace(
                    "? for shortcuts", "⏵⏵ auto mode on (shift+tab to cycle)"
                )
            ),
            id="empty-box-under-echo",
        ),
        # Lazy: the dialog pane is defined further down this module.
        pytest.param(lambda: _SUBMITTED_ECHO + _PERMISSION_PROMPT_PANE, id="permission-dialog"),
    ],
)
def test_inject_user_message_sends_no_extra_enter_after_an_accepted_submit(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    after_submit: Callable[[], str],
) -> None:
    """
    Once the draft leaves the input box, no retry Enter follows.

    Reading the whole framed box must not pick up the submitted message's
    transcript echo above the frame, the mode footer below it, or a boxed
    dialog the started turn opens. Any of those read as a still-pending
    draft would send a retry Enter into the running turn, and on a
    permission dialog that Enter approves the tool.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._CLAUDE_READY_POLL_INTERVAL_S", 0.01
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._SUBMIT_RETRY_INTERVAL_S", 0.02)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._PASTE_SETTLE_S", 0.0)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    tui = {"pane": _composer_pane(), "enters": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Simulate a TUI that accepts the first Enter.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns the simulated pane.
        """
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = _composer_pane().replace(
                "❯ \n", "❯\n  Task: ship the paste\n  submit fix and verify\n"
            )
        if cmd[-1] == "Enter":
            tui["enters"] += 1
            tui["pane"] = after_submit()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message(bridge_dir, content="Task: ship the paste submit fix and verify\n" * 8)

    assert tui["enters"] == 1, f"Expected one submit Enter, got {tui['enters']}."


def test_inject_user_message_retries_enter_for_a_draft_with_invisible_characters(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A draft holding U+FEFF is still recognised, so its swallowed Enter is retried.

    Claude Code keeps Unicode format characters in the draft but never
    renders them, and its first Enter only strips them ("Removed 2
    invisible characters · review and press Enter to send"). A needle that
    kept them never matched the pane, so delivery treated the message as
    sent after that one Enter and it sat unsent.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._CLAUDE_READY_POLL_INTERVAL_S", 0.01
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._SUBMIT_RETRY_INTERVAL_S", 0.02)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._PASTE_SETTLE_S", 0.0)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._PASTE_COMMIT_TIMEOUT_S", 0.2)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    tui = {"pane": _composer_pane(), "enters": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Simulate a TUI that hides U+FEFF and spends the first Enter stripping it.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns the simulated pane.
        """
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = _composer_pane("Task: ship the fix")
        if cmd[-1] == "Enter":
            tui["enters"] += 1
            if tui["enters"] == 1:
                tui["pane"] = _composer_pane("Task: ship the fix").replace(
                    "? for shortcuts",
                    "Removed 2 invisible characters · review and press Enter to send",
                )
            else:
                tui["pane"] = _composer_pane()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message(bridge_dir, content="\ufeff\ufeffTask: ship the fix")

    assert tui["pane"] == _composer_pane(), "The draft was left unsent in the input box."
    assert tui["enters"] == 2


def test_inject_user_message_ignores_rows_below_an_unclosed_input_box(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    With no closing rule under the prompt row, the rows below are not read as the draft.

    Here the started turn's pane shows the empty ``❯`` row directly under
    the last rule, with the mode footer and a status line carrying the
    session title (the prompt's first words) below it. Counting those rows
    as the input box would read the title as a still-pending draft and
    send retry Enters into the running turn.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._CLAUDE_READY_POLL_INTERVAL_S", 0.01
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._SUBMIT_RETRY_INTERVAL_S", 0.02)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._SUBMIT_VERIFY_TIMEOUT_S", 0.5)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._PASTE_SETTLE_S", 0.0)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    unclosed_after_submit = """\
❯ Task: ship the paste submit fix
──────────────────────────────
❯
  ⏵⏵ auto mode on (shift+tab to cycle)
  Task: ship the paste submit fix · Opus
"""
    tui = {"pane": _composer_pane(), "enters": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Simulate a TUI that accepts the first Enter and leaves the box unclosed.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns the simulated pane.
        """
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = _composer_pane("Task: ship the paste submit fix")
        if cmd[-1] == "Enter":
            tui["enters"] += 1
            tui["pane"] = unclosed_after_submit
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message(bridge_dir, content="Task: ship the paste submit fix")

    assert tui["enters"] == 1, f"Expected one submit Enter, got {tui['enters']}."


@pytest.mark.parametrize("capture_lost", [False, True], ids=["draft-remains", "capture-lost"])
def test_inject_user_message_raises_when_draft_never_submits(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capture_lost: bool,
) -> None:
    """
    Injection fails loud when the draft never leaves the input box.

    If every submit Enter is swallowed (e.g. the pane is wedged in a
    dialog), returning success would complete the Omnigent turn with
    the message still sitting unsent in Claude's input box. The
    RuntimeError surfaces as an ExecutorError instead.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._CLAUDE_READY_POLL_INTERVAL_S", 0.01
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._SUBMIT_RETRY_INTERVAL_S", 0.02)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._SUBMIT_VERIFY_TIMEOUT_S", 0.2)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._PASTE_SETTLE_S", 0.0)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    tui = {"pane": _composer_pane(), "enters": 0}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Simulate a TUI where the draft never submits.

        The paste deposits the draft and every Enter is ignored, so
        the input box never clears.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns the
            simulated input-box pane, other calls return rc=0.
        """
        del kwargs
        if "capture-pane" in cmd:
            pane = "" if capture_lost and tui["enters"] else tui["pane"]
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = _composer_pane("fix the flaky test")
        if cmd[-1] == "Enter":
            tui["enters"] += 1
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    error_message = "could not be confirmed" if capture_lost else "message was not delivered"
    with pytest.raises(RuntimeError, match=error_message) as caught:
        inject_user_message(bridge_dir, content="fix the flaky test")
    assert (
        isinstance(caught.value, claude_native_bridge.ClaudeMessageNotAccepted) is not capture_lost
    )
    if capture_lost:
        assert tui["enters"] == 1


def test_inject_user_message_backs_off_enter_retries_on_stalled_tui(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Submit-Enter retries into a stalled TUI back off instead of piling up.

    Every Enter sent while the TUI is unresponsive queues in the pty and
    replays when the TUI recovers; a fixed 1s cadence piles up dozens of
    them over the verify window. The retries must back off exponentially
    (capped), so the eventual replay burst stays small, while a fully
    wedged pane still fails loud at the end of the window.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._CLAUDE_READY_POLL_INTERVAL_S", 0.01
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._SUBMIT_RETRY_INTERVAL_S", 0.05)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._SUBMIT_VERIFY_TIMEOUT_S", 0.5)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._SUBMIT_RETRY_MAX_INTERVAL_S",
        0.2,
        raising=False,
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._PASTE_SETTLE_S", 0.0)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    enters: list[float] = []
    tui = {"pane": _composer_pane()}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Simulate a stalled TUI: the draft commits but no Enter ever lands.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns the
            simulated input-box pane, other calls return rc=0.
        """
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = _composer_pane("fix the flaky test")
        if cmd[-1] == "Enter":
            enters.append(time.monotonic())
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="message was not delivered"):
        inject_user_message(bridge_dir, content="fix the flaky test")

    # The initial submit plus backed-off retries at 0.05/0.1/0.2/0.2s
    # spacing fit ~4 Enters into the 0.5s window; a fixed 0.05s cadence
    # (the regression) fires ~10.
    assert 2 <= len(enters) <= 6, (
        f"Expected few, backed-off Enter retries within the window, got {len(enters)}."
    )


def test_inject_user_message_outlasts_slow_submit_acceptance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    A submit accepted late — past the slow-accept warning threshold — still
    delivers: the bridge warns that the TUI is slow and keeps retrying
    instead of abandoning the committed draft as undelivered.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._CLAUDE_READY_POLL_INTERVAL_S", 0.01
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._SUBMIT_RETRY_INTERVAL_S", 0.02)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._SUBMIT_VERIFY_TIMEOUT_S", 2.0)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._SUBMIT_SLOW_ACCEPT_WARN_S",
        0.1,
        raising=False,
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._PASTE_SETTLE_S", 0.0)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    tui = {"pane": _composer_pane(), "accept_after": None}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Simulate a TUI that only accepts an Enter arriving 0.3s post-paste.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns the
            simulated input-box pane, other calls return rc=0.
        """
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = _composer_pane("fix the flaky test")
            tui["accept_after"] = time.monotonic() + 0.3
        if (
            cmd[-1] == "Enter"
            and tui["accept_after"] is not None
            and time.monotonic() >= tui["accept_after"]
        ):
            tui["pane"] = _composer_pane()  # submitted — input box clears
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with caplog.at_level("WARNING", logger="omnigent.harnesses.claude_native.bridge"):
        inject_user_message(bridge_dir, content="fix the flaky test")

    assert any("not accepted after" in record.getMessage() for record in caplog.records), [
        record.getMessage() for record in caplog.records
    ]


def test_inject_slash_command_outlasts_slow_submit_acceptance(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    The slash-command submit shares the escalating verify: a command only
    accepted past the slow-accept threshold is delivered (with the slow-TUI
    warning) instead of failing the turn.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._CLAUDE_READY_POLL_INTERVAL_S", 0.01
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._SUBMIT_RETRY_INTERVAL_S", 0.02)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._SUBMIT_VERIFY_TIMEOUT_S", 2.0)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._SUBMIT_SLOW_ACCEPT_WARN_S",
        0.1,
        raising=False,
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._PASTE_SETTLE_S", 0.0)
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    tui = {"pane": _composer_pane(), "accept_after": None}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Simulate a TUI that only accepts an Enter arriving 0.3s post-type.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns the
            simulated input-box pane, other calls return rc=0.
        """
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "-l" in cmd and cmd[-1] == "/effort high":
            tui["pane"] = _composer_pane("/effort high")
            tui["accept_after"] = time.monotonic() + 0.3
        if (
            cmd[-1] == "Enter"
            and tui["accept_after"] is not None
            and time.monotonic() >= tui["accept_after"]
        ):
            tui["pane"] = _composer_pane()  # submitted — input box clears
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with caplog.at_level("WARNING", logger="omnigent.harnesses.claude_native.bridge"):
        claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")

    assert any("not accepted after" in record.getMessage() for record in caplog.records), [
        record.getMessage() for record in caplog.records
    ]


@pytest.mark.parametrize(
    ("inject", "key"),
    [(inject_interrupt, "Escape"), (inject_run_in_background, "C-b")],
)
def test_inject_control_key_sends_named_keystroke(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    inject: Callable[[Path], None],
    key: str,
) -> None:
    """
    The interrupt and run-in-background helpers send one named tmux key.

    Without the ``-l`` flag, tmux interprets ``Escape`` and ``C-b`` as
    key names (0x1b and Ctrl+B). If the flag leaks in or the keyword
    changes, Claude won't see a cancel or a background request and the
    web control silently does nothing.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    captured: list[list[str]] = []

    class _FakeCompleted:
        """Fake CompletedProcess returned by the patched subprocess.run."""

        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(cmd: list[str], **kwargs: object) -> _FakeCompleted:
        """
        Record the tmux command argv list.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: A fake CompletedProcess with rc=0.
        """
        del kwargs
        captured.append(cmd)
        return _FakeCompleted()

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject(bridge_dir)

    # One tmux call: send the key (no literal flag). If 2+, a stray
    # Enter or extra key was appended; if 0, the call was skipped.
    assert len(captured) == 1, f"Expected 1 tmux send-keys call, got {len(captured)}."
    assert captured[0] == [
        "tmux",
        "-S",
        "/tmp/example/tmux.sock",
        *_LEAVE_COPY_MODE,
        "send-keys",
        "-t",
        "claude:0.0",
        key,
    ]


def test_inject_interrupt_raises_when_tmux_target_never_published(
    tmp_path: Path,
) -> None:
    """
    inject_interrupt fails loud if tmux.json hasn't been written.

    The runner route catches RuntimeError and returns 503 so the
    Omnigent server falls back to the DBOS cancel path. Swallowing this
    silently would make the stop button appear to work while
    actually doing nothing.
    """
    with pytest.raises(RuntimeError, match="tmux target is not advertised"):
        inject_interrupt(tmp_path / "bridge", timeout_s=0.0)


def test_inject_interrupt_raises_on_tmux_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Non-zero tmux exit propagates as RuntimeError with stderr context.

    Mirrors :func:`inject_user_message` so the runner route can
    distinguish a bridge-not-ready error from a transport failure
    via the message.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    class _FakeCompleted:
        """Fake CompletedProcess returning a non-zero exit code."""

        returncode = 1
        stdout = ""
        stderr = "no server running on /tmp/example/tmux.sock"

    def _fake_run(cmd: list[str], **kwargs: object) -> _FakeCompleted:
        """
        Return a fake non-zero CompletedProcess.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: A fake CompletedProcess with rc=1.
        """
        del cmd, kwargs
        return _FakeCompleted()

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="no server running"):
        inject_interrupt(bridge_dir)


def test_kill_session_issues_kill_session_on_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    kill_session issues exactly ``tmux kill-session -t <target>``.

    This is the hard-stop the web UI's "Stop session" affordance
    relies on. If it regressed to ``send-keys`` (the interrupt path)
    the session would merely have its current response cancelled and
    stay alive, so the stop button would silently fail to terminate
    the session. A single kill-session call on the advertised target
    is the only thing that ends the ``claude`` process.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="main",
    )

    captured: list[list[str]] = []

    class _FakeCompleted:
        """Fake CompletedProcess returned by the patched subprocess.run."""

        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(cmd: list[str], **kwargs: object) -> _FakeCompleted:
        """
        Record the tmux command argv list.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: A fake CompletedProcess with rc=0.
        """
        del kwargs
        captured.append(cmd)
        return _FakeCompleted()

    monkeypatch.setattr("subprocess.run", _fake_run)
    kill_session(bridge_dir)

    # Exactly one tmux call: kill-session on the advertised target.
    # If 0, the kill was skipped; if it carried send-keys/-l/a key
    # name, it's the interrupt path and wouldn't terminate the pane.
    assert len(captured) == 1, f"Expected 1 tmux kill-session call, got {len(captured)}."
    assert captured[0] == [
        "tmux",
        "-S",
        "/tmp/example/tmux.sock",
        "kill-session",
        "-t",
        "main",
    ]


def test_kill_session_raises_when_tmux_target_never_published(
    tmp_path: Path,
) -> None:
    """
    kill_session fails loud if tmux.json was never written.

    The runner handler catches RuntimeError and returns 503 (best
    effort — a missing target means there is no live session to
    kill). Swallowing it silently would make the stop button appear
    to work while doing nothing.
    """
    with pytest.raises(RuntimeError, match="tmux target is not advertised"):
        kill_session(tmp_path / "bridge", timeout_s=0.0)


@pytest.mark.parametrize(
    "stderr",
    [
        "no server running on /tmp/example/tmux.sock",
        "can't find session: main",
        pytest.param(
            "error connecting to /tmp/example/tmux.sock (No such file or directory)",
            id="socket-removed-after-idle-cleanup",
        ),
    ],
)
def test_kill_session_is_idempotent_when_tmux_is_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    stderr: str,
) -> None:
    """A stale tmux advertisement still counts as a successful stop."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="main",
    )

    class _FakeCompleted:
        """Fake CompletedProcess returning a non-zero exit code."""

        returncode = 1
        stdout = ""

    def _fake_run(cmd: list[str], **kwargs: object) -> _FakeCompleted:
        """Return a fake non-zero CompletedProcess."""
        del cmd, kwargs
        result = _FakeCompleted()
        result.stderr = stderr
        return result

    monkeypatch.setattr("subprocess.run", _fake_run)
    kill_session(bridge_dir)


def test_kill_session_raises_on_unexpected_tmux_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Unexpected tmux failures remain visible to the stop caller."""
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="main",
    )

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del cmd, kwargs
        return SimpleNamespace(returncode=1, stdout="", stderr="permission denied")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="permission denied"):
        kill_session(bridge_dir)


def test_expected_close_marks_the_pane_before_the_kill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A kill Omnigent asks for marks the pane's private dir before tmux kills it.

    The runner reads the pane's exit moments later. The marker must already
    exist when the kill runs, or the exit reads as the terminal dying on its own.
    """
    private_dir = tmp_path / "omnigent-terminal-pane"
    private_dir.mkdir()
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=private_dir / "tmux.sock",
        tmux_target="main",
    )
    marked_at_kill: list[bool] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del cmd, kwargs
        marked_at_kill.append(pane_closed_by_omnigent(private_dir))
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    kill_session(bridge_dir, expected_close=True)

    assert marked_at_kill == [True]
    assert pane_closed_by_omnigent(private_dir)


def test_failed_expected_close_kill_leaves_no_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A kill that fails did not close the pane, so a later exit is still a crash."""
    private_dir = tmp_path / "omnigent-terminal-pane"
    private_dir.mkdir()
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=private_dir / "tmux.sock",
        tmux_target="main",
    )

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        del cmd, kwargs
        return SimpleNamespace(returncode=1, stdout="", stderr="permission denied")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="permission denied"):
        kill_session(bridge_dir, expected_close=True)

    assert not pane_closed_by_omnigent(private_dir)
    assert not pane_killed_by_omnigent(private_dir)


def test_kill_session_without_expected_close_leaves_no_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The stop affordance marks Omnigent's kill but not an expected close."""
    private_dir = tmp_path / "omnigent-terminal-pane"
    private_dir.mkdir()
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=private_dir / "tmux.sock",
        tmux_target="main",
    )

    monkeypatch.setattr(
        "subprocess.run",
        lambda cmd, **kwargs: SimpleNamespace(returncode=0, stdout="", stderr=""),
    )
    kill_session(bridge_dir)

    assert not pane_closed_by_omnigent(private_dir)
    assert pane_killed_by_omnigent(private_dir)


def test_inject_slash_command_clears_draft_pastes_literal_then_enter(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Slash commands refocus and clear the composer before literal paste and Enter.

    The clear kills any draft the user is mid-typing — otherwise the paste
    concatenates and Enter submits ``<draft>/effort high``. ``-l`` is
    required so tmux pastes ``/`` and spaces literally; Enter submits.
    Every capture here is an idle composer that never shows the typed
    command, so this also pins the fail-soft path: a never-identifiable
    draft still gets the single blind submit.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    captured: list[list[str]] = []

    class _FakeCompleted:
        """Fake CompletedProcess returned by the patched subprocess.run."""

        returncode = 0
        stdout = ""
        stderr = ""

    def _fake_run(cmd: list[str], **kwargs: object) -> _FakeCompleted:
        """Record one tmux invocation; return rc=0 and an idle composer."""
        del kwargs
        captured.append(cmd)
        result = _FakeCompleted()
        if "capture-pane" in cmd:
            result.stdout = _composer_pane()
        return result

    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr(claude_native_bridge, "time", _VirtualClock())
    claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")

    # Four keystroke calls in order: Space, composer clear, literal paste,
    # Enter. A missing clear lets the draft concatenate.
    # capture-pane calls (the delivery-verification polls) are not keystrokes.
    keystrokes = [cmd for cmd in captured if "send-keys" in cmd]
    assert len(keystrokes) == 4, (
        f"Expected 4 tmux send-keys calls (Space + clear + paste + Enter), got {len(keystrokes)}."
    )
    refocus, clear, paste, submit = keystrokes
    assert refocus[-1] == "Space"
    assert clear == [
        "tmux",
        "-S",
        "/tmp/example/tmux.sock",
        *_LEAVE_COPY_MODE,
        "send-keys",
        "-l",
        "-t",
        "claude:0.0",
        _CLEAR_ONE_ROW_COMPOSER,
    ]
    assert paste == [
        "tmux",
        "-S",
        "/tmp/example/tmux.sock",
        *_LEAVE_COPY_MODE,
        "send-keys",
        "-l",
        "-t",
        "claude:0.0",
        "/effort high",
    ]
    assert submit == [
        "tmux",
        "-S",
        "/tmp/example/tmux.sock",
        *_LEAVE_COPY_MODE,
        "send-keys",
        "-t",
        "claude:0.0",
        "Enter",
    ]


def test_tmux_injections_are_serialized_per_bridge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A slash command cannot overtake a user message on the same pane."""
    bridge_dir = tmp_path / "bridge"
    first_injection_entered = threading.Event()
    release_first_injection = threading.Event()
    second_lock_acquire_started = threading.Event()
    wait_call_threads: list[str] = []
    errors: list[BaseException] = []

    class ObservedInjectionLock:
        """Signal when a competing injection tries to acquire the pane lock."""

        def __init__(self) -> None:
            self._lock = threading.Lock()
            self._counter_lock = threading.Lock()
            self._acquire_count = 0

        def acquire(self, *, timeout: float = -1) -> bool:
            with self._counter_lock:
                self._acquire_count += 1
                if self._acquire_count == 2:
                    second_lock_acquire_started.set()
            return self._lock.acquire(timeout=timeout)

        def release(self) -> None:
            self._lock.release()

    lock_key = os.path.normcase(os.path.abspath(os.fspath(bridge_dir)))
    monkeypatch.setitem(
        claude_native_bridge._INJECTION_LOCKS,
        lock_key,
        ObservedInjectionLock(),
    )

    def wait_for_tmux_info(_bridge_dir: Path, *, timeout_s: float) -> dict[str, str]:
        del timeout_s
        wait_call_threads.append(threading.current_thread().name)
        if len(wait_call_threads) == 1:
            first_injection_entered.set()
            assert release_first_injection.wait(timeout=2)
        return {"socket_path": "/tmp/tmux.sock", "tmux_target": "claude:0.0"}

    monkeypatch.setattr(claude_native_bridge, "_wait_for_tmux_info", wait_for_tmux_info)
    monkeypatch.setattr(claude_native_bridge, "_restore_occupied_input", lambda *_a, **_k: None)
    monkeypatch.setattr(
        claude_native_bridge, "_wait_for_claude_prompt_ready", lambda *_a, **_k: None
    )
    monkeypatch.setattr(claude_native_bridge, "_paste_and_submit", lambda *_a, **_k: None)
    monkeypatch.setattr(claude_native_bridge, "_run_tmux", lambda *_args: None)
    monkeypatch.setattr(claude_native_bridge, "_capture_pane", lambda *_args: _composer_pane())
    monkeypatch.setattr(claude_native_bridge, "_PASTE_COMMIT_TIMEOUT_S", 0.0)
    monkeypatch.setattr(claude_native_bridge, "_PASTE_SETTLE_S", 0.0)

    def run_user_message() -> None:
        try:
            inject_user_message(bridge_dir, content="seed prompt")
        except BaseException as exc:  # pragma: no cover - assertion aid
            errors.append(exc)

    def run_slash_command() -> None:
        try:
            claude_native_bridge.inject_slash_command(bridge_dir, command="/effort medium")
        except BaseException as exc:  # pragma: no cover - assertion aid
            errors.append(exc)

    user_thread = threading.Thread(target=run_user_message, name="user-message")
    slash_thread = threading.Thread(target=run_slash_command, name="slash-command")
    user_thread.start()
    assert first_injection_entered.wait(timeout=2)
    slash_thread.start()

    assert second_lock_acquire_started.wait(timeout=2)
    assert wait_call_threads == ["user-message"]

    release_first_injection.set()
    user_thread.join(timeout=2)
    slash_thread.join(timeout=2)

    assert not user_thread.is_alive()
    assert not slash_thread.is_alive()
    assert errors == []
    assert wait_call_threads == ["user-message", "slash-command"]


@pytest.mark.parametrize(
    "bad_command",
    [
        "",
        "effort high",  # missing leading slash
        "/effort high\nrm -rf /",  # multi-line
    ],
)
def test_inject_slash_command_rejects_invalid_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_command: str,
) -> None:
    """
    Malformed slash commands raise ValueError before touching tmux.

    No leading ``/`` would type as plain text; a stray newline would
    chain a second command. Validation must fire before the tmux call
    so the route returns 4xx instead of silently appearing to succeed.
    """
    # No tmux.json published — validation must reject before the
    # wait-for-tmux path, proving the check is up front.
    bridge_dir = tmp_path / "bridge"

    def _fake_run(cmd: list[str], **kwargs: object) -> object:
        """Fail the test if tmux is invoked for an invalid command."""
        del cmd, kwargs
        raise AssertionError("subprocess.run must not be called for invalid commands")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(ValueError):
        claude_native_bridge.inject_slash_command(bridge_dir, command=bad_command)


def test_cycleable_permission_modes_match_the_server_patch_vocabulary() -> None:
    """
    The bridge and the Sessions API accept the same set of modes.

    PATCH validates ``permission_mode`` against its own frozenset before
    forwarding, so a mode in one set but not the other is either
    unreachable (rejected at the API after the UI offered it) or
    reachable but un-offerable. Pin them together.
    """
    from omnigent.server.routes._sessions.common import _CLAUDE_NATIVE_PERMISSION_MODES

    assert set(claude_native_bridge.CYCLEABLE_PERMISSION_MODES) == set(
        _CLAUDE_NATIVE_PERMISSION_MODES
    ), "Bridge cycleable modes and the Sessions API's accepted modes must match."


def test_readable_permission_modes_match_the_server_read_back_vocabulary() -> None:
    """
    Every footer the bridge can read is a mode the Sessions API accepts back.

    The forwarder posts the parsed footer as ``external_permission_mode_change``;
    a mode readable here but unknown there is rejected on every poll.
    """
    from omnigent.server.routes._sessions.common import (
        _CLAUDE_NATIVE_READABLE_PERMISSION_MODES,
    )

    assert set(claude_native_bridge._PERMISSION_MODE_FOOTERS) == set(
        _CLAUDE_NATIVE_READABLE_PERMISSION_MODES
    ), "Bridge readable footers and the Sessions API's read-back modes must match."


class _FakeModeCycleTmux:
    """
    Stand-in tmux whose pane renders Claude's permission-mode footer.

    ``BTab`` advances a cycle of modes; ``capture-pane`` renders the
    current one exactly as Claude Code's TUI does, so the cycler under
    test reads real footer text. Construct with a cycle that omits
    ``auto`` to model an account where the mode is unreachable.
    """

    def __init__(
        self,
        cycle: list[str],
        *,
        start: str = "default",
        stale_reads: int = 0,
    ) -> None:
        self.cycle = cycle
        self.index = cycle.index(start)
        self.presses = 0
        # Captures right after a BTab that still render the PREVIOUS mode,
        # modelling the TUI's asynchronous repaint.
        self.stale_reads = stale_reads
        self._pending_stale = 0
        self._prev_index = self.index

    _FOOTERS = {
        "default": "⏸ manual mode on",
        "acceptEdits": "⏵⏵ accept edits on (shift+tab to cycle)",
        "plan": "⏸ plan mode on (shift+tab to cycle)",
        "auto": "⏵⏵ auto mode on (shift+tab to cycle)",
        "bypassPermissions": "⏵⏵ bypass permissions on (shift+tab to cycle)",
        "dontAsk": "⏵⏵ don't ask on (shift+tab to cycle)",
    }

    def run(self, cmd: list[str], **kwargs: object) -> object:
        """Serve capture-pane / send-keys like the real tmux binary."""
        del kwargs
        if "capture-pane" in cmd:
            # Serve the pre-keystroke mode for the first `stale_reads`
            # captures after a press, the way a mid-repaint pane does.
            index = self.index
            if self._pending_stale > 0:
                self._pending_stale -= 1
                index = self._prev_index
            # Include the input box so the readiness gate passes, then
            # the status + mode footer rows Claude renders beneath it.
            pane = (
                "╭──────────────╮\n"
                "❯ \n"
                "╰──────────────╯\n"
                "  Opus 5 │ 0/1M (0%)\n"
                f"  {self._FOOTERS[self.cycle[index]]}\n"
            )
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        if cmd[-1] == "BTab":
            self.presses += 1
            self._prev_index = self.index
            self.index = (self.index + 1) % len(self.cycle)
            self._pending_stale = self.stale_reads
        return SimpleNamespace(returncode=0, stdout="", stderr="")


@pytest.mark.parametrize(
    "target",
    ["auto", "plan", "acceptEdits", "default"],
)
def test_set_permission_mode_cycles_until_target_renders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
) -> None:
    """
    Every cycle-reachable mode is reached by pressing shift+tab.

    Claude Code has no non-interactive mode command, so the switch
    walks its shift+tab cycle and reads the pane footer to confirm
    where it landed.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    fake = _FakeModeCycleTmux(["default", "acceptEdits", "plan", "auto"])
    monkeypatch.setattr("subprocess.run", fake.run)

    got = claude_native_bridge.set_permission_mode(bridge_dir, mode=target, timeout_s=5.0)

    assert got == target, f"Expected the pane to settle on {target!r}, got {got!r}."


def test_set_permission_mode_waits_out_a_stale_mode_footer(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A pane still showing the old mode doesn't stall the walk.

    Claude repaints the footer asynchronously, so a capture taken right
    after shift+tab can still render the PREVIOUS mode. Treating that as
    the landed mode makes the cycler think the keystroke did nothing: it
    keeps pressing while reading one mode behind, and a reachable target
    (e.g. ``auto``, the last mode in the cycle) is reported unreachable.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    # Two stale captures per press — enough that a reader accepting the
    # first non-empty footer always lags a mode behind.
    fake = _FakeModeCycleTmux(
        ["default", "acceptEdits", "plan", "auto"],
        stale_reads=2,
    )
    monkeypatch.setattr("subprocess.run", fake.run)

    got = claude_native_bridge.set_permission_mode(bridge_dir, mode="auto", timeout_s=5.0)

    assert got == "auto", f"Expected the walk to reach auto despite stale reads, got {got!r}."
    # 3 presses walk default → acceptEdits → plan → auto. More means the
    # cycler was re-pressing on stale reads and lapped past the target.
    assert fake.presses == 3, f"Expected 3 presses to reach auto, got {fake.presses}."


def test_set_permission_mode_is_a_noop_when_already_in_target(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Re-requesting the current mode sends no keystrokes.

    Without this the cycler would lap the whole cycle to return to
    where it started, flashing every intermediate mode on the pane.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    fake = _FakeModeCycleTmux(["default", "acceptEdits", "plan", "auto"], start="auto")
    monkeypatch.setattr("subprocess.run", fake.run)

    got = claude_native_bridge.set_permission_mode(bridge_dir, mode="auto", timeout_s=5.0)

    assert got == "auto"
    assert fake.presses == 0, f"Expected no shift+tab presses, got {fake.presses}."


def test_set_permission_mode_raises_when_target_not_in_cycle(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An unreachable mode fails loud instead of landing somewhere else.

    ``auto`` is only in the cycle for accounts that have the mode. A
    fixed press count would silently leave the session in whatever mode
    it happened to land on, so the cycler gives up and reports the modes
    it actually saw.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    # No ``auto`` in this session's cycle.
    fake = _FakeModeCycleTmux(["default", "acceptEdits", "plan"])
    monkeypatch.setattr("subprocess.run", fake.run)

    with pytest.raises(RuntimeError, match="not available in this session's cycle"):
        claude_native_bridge.set_permission_mode(bridge_dir, mode="auto", timeout_s=5.0)


@pytest.mark.parametrize(
    ("target", "presses"),
    [("auto", 1), ("acceptEdits", 3)],
)
def test_set_permission_mode_leaves_a_bypass_launched_pane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    presses: int,
) -> None:
    """
    A session launched into bypass can still be switched to a cycle mode.

    Bypass is launch-only, so it is not a switch target, but the pane's
    ``bypass permissions on`` footer must still read as the current mode:
    without that the cycler cannot tell where it is starting from and gives
    up before pressing anything. From bypass the TUI cycles
    bypass → auto → manual → accept edits → plan, so ``auto`` is one press
    away and ``acceptEdits`` three.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    fake = _FakeModeCycleTmux(
        ["bypassPermissions", "auto", "default", "acceptEdits", "plan"],
        start="bypassPermissions",
    )
    monkeypatch.setattr("subprocess.run", fake.run)

    got = claude_native_bridge.set_permission_mode(bridge_dir, mode=target, timeout_s=5.0)

    assert got == target
    assert fake.presses == presses, f"Expected {presses} presses, got {fake.presses}."


@pytest.mark.parametrize(
    ("target", "presses"),
    [("default", 1), ("acceptEdits", 2), ("plan", 3)],
)
def test_set_permission_mode_leaves_a_dont_ask_launched_pane(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    target: str,
    presses: int,
) -> None:
    """
    A session launched into don't-ask can still be switched to a cycle mode.

    Like bypass, don't-ask is launch-only and not a switch target, but its
    ``don't ask on`` footer must read as the current mode so the cycler has
    a starting point. From don't-ask the TUI cycles don't ask → manual →
    accept edits → plan and never returns to don't-ask.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    fake = _FakeModeCycleTmux(["dontAsk", "default", "acceptEdits", "plan"], start="dontAsk")
    monkeypatch.setattr("subprocess.run", fake.run)

    got = claude_native_bridge.set_permission_mode(bridge_dir, mode=target, timeout_s=5.0)

    assert got == target
    assert fake.presses == presses, f"Expected {presses} presses, got {fake.presses}."


@pytest.mark.parametrize("bad_mode", ["dontAsk", "bypassPermissions", "", "nonsense"])
def test_set_permission_mode_rejects_non_cycleable_modes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    bad_mode: str,
) -> None:
    """
    Modes shift+tab can't reach are rejected before touching tmux.

    ``dontAsk`` is never in the cycle and ``bypassPermissions`` only
    joins it when the session launched into it — cycling toward either
    would wander through unrelated modes and then fail.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    def _fake_run(cmd: list[str], **kwargs: object) -> object:
        """Fail the test if tmux is invoked for a rejected mode."""
        del cmd, kwargs
        raise AssertionError("subprocess.run must not be called for a non-cycleable mode")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(ValueError, match="cannot be switched on a running session"):
        claude_native_bridge.set_permission_mode(bridge_dir, mode=bad_mode, timeout_s=5.0)


def test_set_permission_mode_raises_when_footer_never_renders(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A pane with no mode footer fails loud rather than blind-cycling.

    Reading the current mode is what makes the walk deterministic; with
    no footer the cycler cannot know where it started, so pressing
    shift+tab would move the session to an unknown mode.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    def _fake_run(cmd: list[str], **kwargs: object) -> object:
        """Render a mounted input box that never shows a mode footer."""
        del kwargs
        if "capture-pane" in cmd:
            pane = "╭────────╮\n❯ \n╰────────╯\n  Opus 5 │ 0/1M (0%)\n"
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        if cmd[-1] == "BTab":
            raise AssertionError("must not cycle when the current mode is unknown")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    with pytest.raises(RuntimeError, match="did not render a permission-mode footer"):
        claude_native_bridge.set_permission_mode(bridge_dir, mode="auto", timeout_s=5.0)


def test_set_permission_mode_raises_when_tmux_target_never_published(
    tmp_path: Path,
) -> None:
    """
    Missing tmux.json surfaces RuntimeError, mirroring inject_slash_command.

    The runner route catches it and returns 503 so the web UI can show
    "couldn't switch mode" instead of claiming a switch that never
    reached the pane.
    """
    with pytest.raises(RuntimeError, match="tmux target is not advertised"):
        claude_native_bridge.set_permission_mode(
            tmp_path / "bridge",
            mode="auto",
            timeout_s=0.0,
        )


def test_permission_mode_from_pane_reads_the_footer_below_the_input_box() -> None:
    """
    The footer is found beneath the box rule, not at a fixed tail offset.

    A tall footer (extra status rows, concurrent subagent lines) pushes the
    mode line further from the bottom than a fixed window would reach, so a
    tail-only scan would report "unknown" and the picker would hide.
    """
    pane = (
        "● Working on it\n"
        "╭──────────────╮\n"
        "❯ \n"
        "╰──────────────╯\n"
        "  Opus 5 │ 0/1M (0%)\n"
        "  ⏵⏵ auto mode on (shift+tab to cycle)\n"
        "  ↓ 2 subagents running\n"
        "  ⧉ In omnigent\n"
    )

    assert claude_native_bridge._permission_mode_from_pane(pane) == "auto"


def test_permission_mode_from_pane_ignores_a_mode_named_in_the_transcript() -> None:
    """
    Transcript text above the input box can't be misread as the live mode.

    Claude echoing "plan mode on" while *discussing* modes sits above the
    box rule; only the region below it is the live footer. Without the
    anchor the UI would flip to Plan because the agent said the words.
    """
    pane = (
        "● You asked about plan mode on vs auto mode on — here's how they differ.\n"
        "╭──────────────╮\n"
        "❯ \n"
        "╰──────────────╯\n"
        "  ⏸ manual mode on\n"
    )

    assert claude_native_bridge._permission_mode_from_pane(pane) == "default"


def test_permission_mode_from_pane_reads_a_dont_ask_footer() -> None:
    """The launch-only don't-ask footer reads as the current mode, like bypass."""
    pane = (
        "────────────────────────────────────────\n"
        "❯ \n"
        "────────────────────────────────────────\n"
        "  ⏵⏵ don't ask on (shift+tab to cycle)\n"
    )

    assert claude_native_bridge._permission_mode_from_pane(pane) == "dontAsk"


def test_permission_mode_from_pane_returns_none_without_a_footer() -> None:
    """
    A footerless pane reads as unknown, never as a guessed default.

    The forwarder treats ``None`` as "no fresh observation" so a mid-repaint
    capture can't post a spurious switch, and the web picker hides instead
    of showing a mode the session may not be in.
    """
    assert claude_native_bridge._permission_mode_from_pane("") is None
    assert (
        claude_native_bridge._permission_mode_from_pane(
            "╭────────╮\n❯ \n╰────────╯\n  Opus 5 │ 0/1M (0%)\n"
        )
        is None
    )


_BUDGET_RETRY_ROW = (
    '✻ 403 Budget "example-budget" (00000000-0000-0000-0000-000000000000) has reached'
    " its limit of $0.1. To continue, contact an admin to increase the budget."
    " · Retrying in 2s · attempt 3/10"
)


@pytest.mark.parametrize(
    ("row", "expected_error"),
    [
        pytest.param(
            _BUDGET_RETRY_ROW,
            '403 Budget "example-budget" (00000000-0000-0000-0000-000000000000) has reached'
            " its limit of $0.1. To continue, contact an admin to increase the budget.",
            id="full-width",
        ),
        pytest.param(
            '✻ 403 Budget "example-budget" (00000000-0000-… · Retrying in 3s · attempt 3/10',
            '403 Budget "example-budget" (00000000-0000-…',
            id="cut-to-80-columns",
        ),
    ],
)
def test_api_retry_from_pane_reads_the_retry_row(row: str, expected_error: str) -> None:
    """
    Claude Code's retry row yields its status, error text and attempt count.

    Both rows were captured from Claude Code 2.1.283 retrying a gateway budget
    rejection; an 80-column pane cuts the error text but keeps the status.
    """
    pane = (
        "❯ say hi\n"
        "\n"
        f"{row}\n"
        "                                                            ◐ medium · /effort\n"
        "────────────────────────────────────────\n"
        "❯ \n"
        "────────────────────────────────────────\n"
        "  ⏵⏵ auto mode on (shift+tab to cycle) · esc to interrupt\n"
    )

    assert claude_native_bridge._api_retry_from_pane(pane) == claude_native_bridge.ApiRetry(
        status=403,
        error=expected_error,
        attempt=3,
        max_retries=10,
    )


def test_api_retry_from_pane_reports_no_status_for_a_generic_retry() -> None:
    """A retry row that names no HTTP status still parses, with ``status=None``."""
    pane = "✻ Waiting for API response · Retrying in 4s · attempt 1/10\n❯ \n"

    retry = claude_native_bridge._api_retry_from_pane(pane)

    assert retry is not None
    assert retry.status is None
    assert (retry.attempt, retry.max_retries) == (1, 10)


@pytest.mark.parametrize(
    "pane",
    [
        pytest.param("", id="empty"),
        pytest.param("✻ Billowing…\n❯ \n", id="spinner"),
        pytest.param(f"● The row read:\n  {_BUDGET_RETRY_ROW}\n❯ \n", id="quoted-in-transcript"),
    ],
)
def test_api_retry_from_pane_ignores_panes_without_a_retry_row(pane: str) -> None:
    """The working spinner and indented transcript text are not a live retry."""
    assert claude_native_bridge._api_retry_from_pane(pane) is None


def test_read_permission_mode_reports_the_pane_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``read_permission_mode`` captures the pane and returns its footer mode.

    This is the forwarder's only window onto an in-TUI shift+tab: Claude Code
    emits no event on a mode change, so the rendered footer is the signal.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    def _fake_run(cmd: list[str], **kwargs: object) -> object:
        """Render a pane sitting in plan mode."""
        del kwargs
        if "capture-pane" in cmd:
            pane = "╭────────╮\n❯ \n╰────────╯\n  ⏸ plan mode on (shift+tab to cycle)\n"
            return SimpleNamespace(returncode=0, stdout=pane, stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)

    assert claude_native_bridge.read_permission_mode(bridge_dir) == "plan"


def test_read_permission_mode_returns_none_without_a_tmux_target(tmp_path: Path) -> None:
    """
    No published tmux.json reads as unknown instead of raising.

    The forwarder calls this every poll, including before the terminal is up.
    Raising would have to be swallowed by the caller's poll loop; returning
    ``None`` keeps "terminal not ready" and "no footer" on one quiet path.
    """
    assert claude_native_bridge.read_permission_mode(tmp_path / "bridge") is None


def test_inject_slash_command_raises_when_tmux_target_never_published(
    tmp_path: Path,
) -> None:
    """
    Missing tmux.json surfaces RuntimeError, mirroring inject_user_message.

    The runner route catches and returns 503, so AP's PATCH still
    succeeds (effort persisted) and the next spawn picks it up.
    """
    with pytest.raises(RuntimeError, match="tmux target is not advertised"):
        claude_native_bridge.inject_slash_command(
            tmp_path / "bridge",
            command="/effort high",
            timeout_s=0.0,
        )


@pytest.mark.parametrize(
    "advertisement",
    [None, "{", "{}", '{"token":"token"}', '{"token":"token","socket":"/test.sock"}'],
    ids=["missing", "malformed", "empty", "incomplete", "ready"],
)
def test_post_tools_changed_zero_timeout_probes_once_without_waiting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, advertisement: str | None
) -> None:
    if advertisement is not None:
        (tmp_path / "server.json").write_text(advertisement)
    read_json = Mock(wraps=claude_native_bridge._read_json_file)
    connection = Mock()
    connection.getresponse.return_value.status = 200
    connect = Mock(return_value=connection)
    monkeypatch.setattr(claude_native_bridge, "_read_json_file", read_json)
    monkeypatch.setattr(claude_native_bridge, "_control_connection", connect)

    if advertisement is not None and "socket" in advertisement:
        post_tools_changed(tmp_path, timeout_s=0.0)
        connection.request.assert_called_once()
        connection.close.assert_called_once()
    else:
        with pytest.raises(claude_native_bridge.ClaudeBridgeNotReady):
            post_tools_changed(tmp_path, timeout_s=0.0)
        connect.assert_not_called()
    read_json.assert_called_once_with(tmp_path / "server.json")


@pytest.mark.parametrize(
    "transport_error",
    [
        ConnectionRefusedError("bridge unavailable"),
        ConnectionResetError("connection reset"),
        RemoteDisconnected("bridge disconnected"),
        TimeoutError("notification timed out"),
        BadStatusLine("invalid response"),
    ],
)
def test_post_tools_changed_normalizes_transport_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, transport_error: Exception
) -> None:
    monkeypatch.setattr(
        claude_native_bridge,
        "_wait_for_server_info",
        Mock(return_value={"socket": "/tmp/og-mcp-test.sock", "token": "test-token"}),
    )
    monkeypatch.setattr(
        claude_native_bridge,
        "_control_connection",
        lambda server: Mock(request=Mock(side_effect=transport_error)),
    )

    with pytest.raises(RuntimeError, match="failed to notify Claude tool list change") as caught:
        post_tools_changed(tmp_path)

    assert caught.value.__cause__ is transport_error


def test_post_tools_changed_normalizes_server_info_read_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Reading the bridge advertisement can fail for reasons other than the file
    being absent — a runner that has exhausted its file descriptors raises
    ``OSError`` (EMFILE) on the read. That must arrive as the documented
    ``RuntimeError`` so the fire-and-forget caller can swallow it instead of
    leaving an unretrieved task exception behind.
    """
    monkeypatch.setattr(
        claude_native_bridge,
        "_wait_for_server_info",
        Mock(side_effect=OSError(24, "Too many open files")),
    )

    with pytest.raises(RuntimeError, match="failed to read the Claude native bridge server info"):
        post_tools_changed(tmp_path)


def test_post_tools_changed_stops_waiting_when_cancelled(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    read_started = threading.Event()
    cancelled = threading.Event()
    read_json = claude_native_bridge._read_json_file

    def observe_read(path: Path) -> dict[str, Any]:
        read_started.set()
        return read_json(path)

    monkeypatch.setattr(claude_native_bridge, "_read_json_file", observe_read)
    with ThreadPoolExecutor(max_workers=1) as executor:
        notification = executor.submit(
            post_tools_changed, tmp_path, timeout_s=3.0, cancelled=cancelled
        )
        try:
            assert read_started.wait(timeout=1.0)
            assert not notification.done()
            cancelled.set()
            with pytest.raises(RuntimeError, match="notification was cancelled"):
                notification.result(timeout=1.0)
        finally:
            cancelled.set()


def test_post_tools_changed_preserves_programming_errors(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        claude_native_bridge,
        "_wait_for_server_info",
        Mock(return_value={"socket": "/tmp/og-mcp-test.sock", "token": "test-token"}),
    )
    monkeypatch.setattr(
        claude_native_bridge,
        "_control_connection",
        lambda server: Mock(request=Mock(side_effect=ValueError("bug"))),
    )

    with pytest.raises(ValueError, match="bug"):
        post_tools_changed(tmp_path)


@pytest.mark.asyncio
@pytest.mark.parametrize("result_kind", ["text", "images", "image_error"])
@pytest.mark.parametrize("cancellable", [False, True])
async def test_channel_server_relays_active_omnigent_tools(
    result_kind: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subprocess_bridge_root: Path,
    cancellable: bool,
) -> None:
    """
    Active turn tools are advertised to Claude and dispatched through AP.

    This fails if Claude Code can receive web-channel inputs but cannot
    call the Omnigent tools made available to the server-side agent.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT",
        subprocess_bridge_root.parent.parent,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", subprocess_bridge_root
    )
    bridge_dir = prepare_bridge_dir("conv_tools", workspace=tmp_path)
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "omnigent.harnesses.claude_native.bridge",
            "serve-mcp",
            "--bridge-dir",
            str(bridge_dir),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    calls: list[dict[str, object]] = []
    from PIL import Image

    from omnigent.runtime.mcp_tool_result import encode_mcp_image_result
    from omnigent.util.json_types import JsonObject

    image_blocks: list[JsonObject] = []
    for color in ("red", "blue"):
        buffer = io.BytesIO()
        Image.new("RGB", (2, 2), color).save(buffer, format="PNG")
        image_blocks.append(
            {
                "type": "image",
                "data": base64.b64encode(buffer.getvalue()).decode(),
                "mimeType": "image/png",
            }
        )
    image_blocks.append({"type": "text", "text": "After both images: subtract 30; word amber."})

    async def tool_executor(name: str, arguments: dict[str, object]) -> object:
        """
        Capture one relayed tool call.

        :param name: Tool name from Claude's MCP request, e.g.
            ``"sys_custom"``.
        :param arguments: Tool arguments from Claude.
        :returns: Structured tool result.
        """
        calls.append({"name": name, "arguments": arguments})
        if result_kind != "text":
            return json.loads(
                encode_mcp_image_result(image_blocks, is_error=result_kind == "image_error")
            )
        return {"echo": arguments}

    relay = None
    try:
        assert proc.stdin is not None
        assert proc.stdout is not None
        write_json_line(
            proc.stdin,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        initialize = await asyncio.to_thread(read_json_line, proc.stdout, timeout_s=5.0)
        assert initialize["id"] == 1

        relay = start_tool_relay(
            bridge_dir=bridge_dir,
            tools=[
                {
                    "name": "sys_custom",
                    "description": "Test-only active Omnigent tool.",
                    "parameters": {
                        "type": "object",
                        "properties": {"value": {"type": "string"}},
                    },
                }
            ],
            tool_executor=tool_executor,
            loop=asyncio.get_running_loop(),
        )
        post_tools_changed(bridge_dir, cancelled=threading.Event() if cancellable else None)
        changed = await asyncio.to_thread(read_json_line, proc.stdout, timeout_s=5.0)
        assert changed["method"] == "notifications/tools/list_changed"

        write_json_line(
            proc.stdin,
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        )
        listed = await asyncio.to_thread(read_json_line, proc.stdout, timeout_s=5.0)
        listed_tools = listed["result"]["tools"]
        custom_tools = [tool for tool in listed_tools if tool["name"] == "sys_custom"]
        assert custom_tools == [
            {
                "name": "sys_custom",
                "description": "Test-only active Omnigent tool.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"value": {"type": "string"}},
                },
            }
        ]

        write_json_line(
            proc.stdin,
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "sys_custom",
                    "arguments": {"value": "hello"},
                },
            },
        )
        tool_result = await asyncio.to_thread(read_json_line, proc.stdout, timeout_s=5.0)
        assert tool_result["id"] == 3
        if result_kind == "text":
            text = tool_result["result"]["content"][0]["text"]
            assert json.loads(text) == {"echo": {"value": "hello"}}
        else:
            assert tool_result["result"] == {
                "content": image_blocks,
                "isError": result_kind == "image_error",
            }
        assert calls == [{"name": "sys_custom", "arguments": {"value": "hello"}}]
    finally:
        if relay is not None:
            relay.close()
        terminate_process(proc, timeout_s=5)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing", ["advertisement", "url", "token"])
async def test_missing_relay_context_explains_restart_and_recovers(
    tmp_path: Path, missing: str
) -> None:
    """Guard actionable errors without preventing a restored real relay from working."""

    async def execute_tool(name: str, arguments: dict[str, object]) -> object:
        return {"tool": name, "arguments": arguments}

    relay = start_tool_relay(
        bridge_dir=tmp_path,
        tools=[{"name": "sys_custom", "parameters": {"type": "object"}}],
        tool_executor=execute_tool,
        loop=asyncio.get_running_loop(),
    )
    advertisement = tmp_path / "tool_relay.json"
    saved = advertisement.read_text()
    params = {"name": "sys_custom", "arguments": {"value": "hello"}}
    try:
        if missing == "advertisement":
            advertisement.unlink()
        else:
            damaged = json.loads(saved)
            del damaged[missing]
            advertisement.write_text(json.dumps(damaged))
        result = await asyncio.to_thread(
            claude_native_bridge._handle_mcp_request, "tools/call", params, tmp_path
        )
        assert result == {
            "isError": True,
            "content": [
                {
                    "type": "text",
                    "text": json.dumps(
                        {
                            "error": (
                                "Omnigent tools aren't available: this session's connection "
                                "files are missing. If this doesn't clear within a few "
                                "seconds, restart the session."
                            )
                        }
                    ),
                }
            ],
        }
        advertisement.write_text(saved)
        restored = await asyncio.to_thread(
            claude_native_bridge._handle_mcp_request, "tools/call", params, tmp_path
        )
        assert json.loads(restored["content"][0]["text"]) == {
            "tool": "sys_custom",
            "arguments": {"value": "hello"},
        }
    finally:
        relay.close()


@pytest.mark.parametrize("state", ["starting", "lost"])
def test_missing_relay_discovery_distinguishes_startup_and_lost_folders(
    tmp_path: Path, state: str
) -> None:
    """Real folders catch startup false alarms and one session hiding another's warning."""
    folders = [tmp_path / "first_session", tmp_path / "second_session"]
    for folder in folders:
        folder.mkdir()
        if state == "starting":
            (folder / "bridge.json").write_text(json.dumps({"active_session_id": folder.name}))
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            textwrap.dedent("""\
            import json
            import logging
            import sys
            from pathlib import Path
            from omnigent.harnesses.claude_native.bridge import _handle_mcp_request

            logging.basicConfig(level=logging.WARNING)
            for folder in sys.argv[1:]:
                for _ in range(3):
                    print(json.dumps(_handle_mcp_request("tools/list", {}, Path(folder))))
            """),
            *(str(folder) for folder in folders),
        ],
        capture_output=True,
        text=True,
        check=True,
    )
    assert [json.loads(line) for line in result.stdout.splitlines()] == [{"tools": []}] * 6
    if state == "starting":
        assert result.stderr == ""
    else:
        for folder in folders:
            assert result.stderr.count(f"session={folder.name} ") == 1
            assert result.stderr.count(f"missing={folder / 'tool_relay.json'}") == 1
        assert result.stderr.count("Omnigent tools aren't available:") == 2


def test_call_relay_tool_returns_mcp_error_on_read_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A relay POST that times out mid-read returns an MCP error, not a raise.

    Regression test: ``request.urlopen`` raises a bare ``socket.timeout`` /
    ``TimeoutError`` (an ``OSError`` subclass that is NOT a ``URLError``) when
    the relay server accepts the connection but never responds. The previous
    ``except error.URLError`` did not catch it, so the exception propagated up
    through ``_call_mcp_tool`` → ``_stdio_jsonrpc_loop`` and killed the MCP
    server — surfacing to Claude Code as ``-32000: Connection closed``. This
    asserts the call instead yields an ``isError`` MCP result so the stdio
    loop can keep serving.
    """
    started = threading.Event()
    release = threading.Event()

    class _HangingHandler(BaseHTTPRequestHandler):
        """HTTP handler that accepts the request then stalls past the timeout."""

        def log_message(self, format: str, *args: Any) -> None:
            """
            Silence the default per-request stderr logging.

            :param format: Unused format string.
            :param args: Unused format args.
            :returns: None.
            """
            del format, args

        def do_POST(self) -> None:
            """
            Read the request body, then block without replying.

            :returns: None.
            """
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            started.set()
            # Hold the connection open with no response so the client's read
            # times out. Released in the test's finally so the thread exits.
            release.wait(timeout=10.0)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _HangingHandler)
    host, port = httpd.server_address
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()

    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    claude_native_bridge._write_json_file(
        bridge_dir / claude_native_bridge._TOOL_RELAY_FILE,
        {"url": f"http://{host}:{port}", "token": "relay-token", "tools": []},
    )
    # Force a sub-second read timeout so the test is fast; the production
    # value is minutes. The point under test is the exception TYPE handling,
    # not the duration.
    monkeypatch.setattr(claude_native_bridge, "_TOOL_RELAY_POST_TIMEOUT_S", 0.3)

    try:
        result = claude_native_bridge._call_relay_tool(
            bridge_dir, "sys_os_shell", {"command": "echo hi"}
        )
    finally:
        release.set()
        httpd.shutdown()
        httpd.server_close()
        server_thread.join(timeout=5.0)

    assert started.is_set(), "relay server never received the POST"
    # The result is a well-formed MCP error result, NOT a raised exception.
    assert result["isError"] is True
    error_text = json.loads(result["content"][0]["text"])["error"]
    assert "failed to call Omnigent tool relay" in error_text


@pytest.mark.parametrize(
    ("payload", "heartbeat", "reason"),
    [
        (b"", True, "closed before delivering its result"),
        (b"\n \n", True, "closed before delivering its result"),
        (b'{"content":', True, "malformed JSON"),
        (b"[]", True, "non-object JSON"),
        (b'{"content":[{"type":"text","text":"created"}]}', False, None),
    ],
)
def test_call_relay_tool_decodes_complete_or_uncertain_response(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: bytes,
    heartbeat: bool,
    reason: str | None,
) -> None:
    """Legacy success is preserved; missing or invalid results stay uncertain."""

    class Response(io.BytesIO):
        status = 200
        headers = {"X-Omnigent-Relay-Heartbeat": "1"} if heartbeat else {}

    claude_native_bridge._write_json_file(
        tmp_path / claude_native_bridge._TOOL_RELAY_FILE,
        {"url": "http://127.0.0.1:12345", "token": "test-token"},
    )
    monkeypatch.setattr(
        claude_native_bridge.request, "urlopen", lambda *_args, **_kwargs: Response(payload)
    )
    result = claude_native_bridge._call_relay_tool(tmp_path, "sys_scheduled_task_create", {})
    if reason is None:
        assert result == {"content": [{"type": "text", "text": "created"}]}
        return
    assert result["isError"]
    message = json.loads(result["content"][0]["text"])["error"]
    assert "Completion is unknown" in message
    assert "check the affected state before retrying" in message
    assert reason in message


@pytest.mark.asyncio
async def test_serve_mcp_survives_handler_exception_and_keeps_serving(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subprocess_bridge_root: Path,
) -> None:
    """
    An exception handling one request becomes -32603 and the server lives.

    Regression test for the bridge crash: an *uncaught* exception while
    handling ONE ``tools/call`` must not tear down the long-lived stdio MCP
    server. The relay backend returns invalid UTF-8 bytes, so
    ``_call_relay_tool``'s ``resp.read().decode("utf-8")`` raises
    ``UnicodeDecodeError`` — a ``ValueError`` that is NOT an ``OSError``, so
    it escapes the ``except OSError`` clause and propagates out of
    ``_handle_mcp_request``. The loop's per-request guard must convert it into
    a JSON-RPC ``-32603`` error for the offending call, and a SUBSEQUENT
    ``tools/list`` on the same process must still succeed — proving the server
    did not exit (which Claude would otherwise see as
    ``-32000: Connection closed``). Without the guard, the decode error kills
    ``_serve_mcp`` and the ``tools/list`` read below times out.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT",
        subprocess_bridge_root.parent.parent,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", subprocess_bridge_root
    )
    bridge_dir = prepare_bridge_dir("conv_crash", workspace=tmp_path)

    # A relay server that returns HTTP 200 with invalid UTF-8 bytes. This
    # makes _call_relay_tool's resp.read().decode("utf-8") raise
    # UnicodeDecodeError (a ValueError, NOT an OSError), which the function's
    # except OSError does not catch — so the exception propagates up to the
    # stdio loop and exercises the per-request guard under test. The relay
    # tool name must appear in tool_relay.json so _call_mcp_tool routes to
    # _call_relay_tool.
    class _InvalidUtf8Handler(BaseHTTPRequestHandler):
        """HTTP handler that replies 200 with an undecodable body."""

        def log_message(self, format: str, *args: Any) -> None:
            """
            Silence the default per-request stderr logging.

            :param format: Unused format string.
            :param args: Unused format args.
            :returns: None.
            """
            del format, args

        def do_POST(self) -> None:
            """
            Reply with bytes that are not valid UTF-8.

            :returns: None.
            """
            length = int(self.headers.get("Content-Length", "0"))
            self.rfile.read(length)
            # 0xFF/0xFE are never valid UTF-8 lead bytes → decode() raises.
            body = b"\xff\xfe\xfa"
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    httpd = ThreadingHTTPServer(("127.0.0.1", 0), _InvalidUtf8Handler)
    host, port = httpd.server_address
    server_thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    server_thread.start()
    claude_native_bridge._write_json_file(
        bridge_dir / claude_native_bridge._TOOL_RELAY_FILE,
        {
            "url": f"http://{host}:{port}",
            "token": "relay-token",
            "tools": [
                {
                    "name": "sys_flaky",
                    "description": "Relay tool whose backend returns undecodable bytes.",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
        },
    )

    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "omnigent.harnesses.claude_native.bridge",
            "serve-mcp",
            "--bridge-dir",
            str(bridge_dir),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdin is not None
        assert proc.stdout is not None
        write_json_line(
            proc.stdin,
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        )
        initialize = await asyncio.to_thread(read_json_line, proc.stdout, timeout_s=5.0)
        assert initialize["id"] == 1

        # Call the flaky relay tool. Decoding the undecodable response raises
        # UnicodeDecodeError, which escapes _call_relay_tool's except OSError
        # and is caught by the loop's per-request guard.
        write_json_line(
            proc.stdin,
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "sys_flaky", "arguments": {}},
            },
        )
        call_result = await asyncio.to_thread(read_json_line, proc.stdout, timeout_s=5.0)
        assert call_result["id"] == 2
        # The guard reports the uncaught exception as a JSON-RPC -32603
        # ("Internal error") response — NOT a normal MCP error result. This is
        # the assertion that fails if the guard is removed (the call would get
        # no response because the server would have exited).
        assert call_result["error"]["code"] == -32603
        assert "result" not in call_result

        # The decisive assertion: the server is STILL ALIVE and answers the
        # next request. Before the per-request loop guard, the exception above
        # would have exited the process and this read would time out.
        write_json_line(
            proc.stdin,
            {"jsonrpc": "2.0", "id": 3, "method": "tools/list", "params": {}},
        )
        listed = await asyncio.to_thread(read_json_line, proc.stdout, timeout_s=5.0)
        assert listed["id"] == 3
        assert "tools" in listed["result"]
    finally:
        httpd.shutdown()
        httpd.server_close()
        server_thread.join(timeout=5.0)
        terminate_process(proc, timeout_s=5)


@pytest.mark.parametrize("concurrent_method", ["ping", "tools/call"])
def test_serve_mcp_answers_while_relay_call_is_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    concurrent_method: str,
) -> None:
    """A slow relay call must not stop the stdio server from serving peers."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    blocked_call_started = threading.Event()
    release_blocked_call = threading.Event()
    requests: queue.Queue[bytes] = queue.Queue()
    responses: queue.Queue[dict[str, Any]] = queue.Queue()

    class _QueuedStdin:
        """Minimal binary stdin stream driven by a queue."""

        buffer: _QueuedStdin

        def __init__(self) -> None:
            self.buffer = self

        def readline(self) -> bytes:
            return requests.get(timeout=5.0)

    def _write_request(payload: dict[str, object]) -> None:
        requests.put((json.dumps(payload) + "\n").encode("utf-8"))

    def _call_relay_tool(
        bridge_dir: Path,
        name: str,
        arguments: dict[str, Any],
        **_kwargs: object,
    ) -> dict[str, Any]:
        del bridge_dir, arguments
        if name == "sys_slow":
            blocked_call_started.set()
            release_blocked_call.wait(timeout=10.0)
            return {"content": [{"type": "text", "text": "slow-done"}]}
        return {"content": [{"type": "text", "text": "fast-done"}]}

    monkeypatch.setattr(claude_native_bridge.sys, "stdin", _QueuedStdin())
    monkeypatch.setattr(
        claude_native_bridge, "_read_relay_tool_names", lambda _path: {"sys_slow", "sys_fast"}
    )
    monkeypatch.setattr(claude_native_bridge, "_call_relay_tool", _call_relay_tool)
    monkeypatch.setattr(
        claude_native_bridge,
        "_write_jsonrpc",
        lambda payload, _lock, **_kwargs: responses.put(payload),
    )
    server_thread = threading.Thread(
        target=claude_native_bridge._stdio_jsonrpc_loop,
        args=(threading.Lock(), bridge_dir),
        daemon=True,
    )
    server_thread.start()
    try:
        _write_request(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "sys_slow", "arguments": {}},
            }
        )
        assert blocked_call_started.wait(timeout=5.0)

        if concurrent_method == "ping":
            concurrent_request: dict[str, object] = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "ping",
                "params": {},
            }
        else:
            concurrent_request = {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "sys_fast", "arguments": {}},
            }
        _write_request(concurrent_request)

        concurrent_response = responses.get(timeout=1.0)
        assert concurrent_response["id"] == 2
        if concurrent_method == "ping":
            assert concurrent_response["result"] == {}
        else:
            assert concurrent_response["result"]["content"][0]["text"] == "fast-done"

        release_blocked_call.set()
        blocked_response = responses.get(timeout=5.0)
        assert blocked_response["id"] == 1
    finally:
        release_blocked_call.set()
        requests.put(b"")
        server_thread.join(timeout=5.0)


def test_serve_mcp_rejects_at_concurrency_cap_and_keeps_serving(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A saturated request cap rejects work without stopping the server."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    blocked_call_started = threading.Event()
    release_blocked_call = threading.Event()
    requests: queue.Queue[bytes] = queue.Queue()
    responses: queue.Queue[dict[str, Any]] = queue.Queue()

    class _QueuedStdin:
        """Minimal binary stdin stream driven by a queue."""

        buffer: _QueuedStdin

        def __init__(self) -> None:
            self.buffer = self

        def readline(self) -> bytes:
            return requests.get(timeout=5.0)

    def _write_request(request_id: int) -> None:
        requests.put(
            (json.dumps({"jsonrpc": "2.0", "id": request_id, "method": "ping"}) + "\n").encode()
        )

    def _handle_mcp_request(
        method: str,
        params: object,
        request_bridge_dir: Path,
    ) -> dict[str, object]:
        del method, params, request_bridge_dir
        if not blocked_call_started.is_set():
            blocked_call_started.set()
            release_blocked_call.wait(timeout=10.0)
        return {}

    monkeypatch.setattr(claude_native_bridge, "_MAX_CONCURRENT_MCP_REQUESTS", 1)
    monkeypatch.setattr(claude_native_bridge.sys, "stdin", _QueuedStdin())
    monkeypatch.setattr(claude_native_bridge, "_handle_mcp_request", _handle_mcp_request)
    monkeypatch.setattr(
        claude_native_bridge,
        "_write_jsonrpc",
        lambda payload, _lock, **_kwargs: responses.put(payload),
    )
    server_thread = threading.Thread(
        target=claude_native_bridge._stdio_jsonrpc_loop,
        args=(threading.Lock(), bridge_dir),
        daemon=True,
    )
    server_thread.start()
    try:
        _write_request(1)
        assert blocked_call_started.wait(timeout=5.0)

        _write_request(2)
        rejected = responses.get(timeout=1.0)
        assert rejected == {
            "jsonrpc": "2.0",
            "id": 2,
            "error": {"code": -32000, "message": "server busy"},
        }

        release_blocked_call.set()
        assert responses.get(timeout=5.0)["id"] == 1
        for request_thread in threading.enumerate():
            if request_thread.name == "claude-native-mcp-request":
                request_thread.join(timeout=5.0)
                assert not request_thread.is_alive()
        _write_request(3)
        assert responses.get(timeout=5.0) == {"jsonrpc": "2.0", "id": 3, "result": {}}
    finally:
        release_blocked_call.set()
        requests.put(b"")
        server_thread.join(timeout=5.0)


def test_serve_mcp_rejects_when_request_thread_cannot_start(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A request-thread start failure rejects calls without stopping the server."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    requests: queue.Queue[bytes] = queue.Queue()
    responses: queue.Queue[dict[str, Any]] = queue.Queue()

    class _QueuedStdin:
        """Minimal binary stdin stream driven by a queue."""

        buffer: _QueuedStdin

        def __init__(self) -> None:
            self.buffer = self

        def readline(self) -> bytes:
            return requests.get(timeout=5.0)

    real_thread = threading.Thread

    class _FailingThread(real_thread):
        """Request thread whose start simulates OS resource exhaustion."""

        def start(self) -> None:
            raise RuntimeError("can't start new thread")

    def _write_request(request_id: int) -> None:
        requests.put(
            (json.dumps({"jsonrpc": "2.0", "id": request_id, "method": "ping"}) + "\n").encode()
        )

    monkeypatch.setattr(claude_native_bridge, "_MAX_CONCURRENT_MCP_REQUESTS", 1)
    monkeypatch.setattr(claude_native_bridge.sys, "stdin", _QueuedStdin())
    monkeypatch.setattr(claude_native_bridge, "_McpRequestThread", _FailingThread)
    monkeypatch.setattr(
        claude_native_bridge,
        "_write_jsonrpc",
        lambda payload, _lock, **_kwargs: responses.put(payload),
    )
    server_thread = real_thread(
        target=claude_native_bridge._stdio_jsonrpc_loop,
        args=(threading.Lock(), bridge_dir),
        daemon=True,
    )
    server_thread.start()
    try:
        for request_id in (1, 2):
            _write_request(request_id)
            assert responses.get(timeout=5.0) == {
                "jsonrpc": "2.0",
                "id": request_id,
                "error": {"code": -32000, "message": "server busy"},
            }
    finally:
        requests.put(b"")
        server_thread.join(timeout=5.0)


@pytest.mark.asyncio
async def test_start_tool_relay_accepts_pi_native_bridge_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Relay startup accepts Pi-native's persistent bridge root."""
    from omnigent.harnesses.pi_native import bridge as pi_native_bridge

    pi_root = tmp_path / ".omnigent" / "pi-native"
    monkeypatch.setattr("omnigent.harnesses.pi_native.bridge._BRIDGE_ROOT", pi_root)
    bridge_dir = pi_native_bridge.prepare_bridge_dir("conv_pi")
    relay_file = bridge_dir / claude_native_bridge._TOOL_RELAY_FILE

    async def _executor(name: str, arguments: dict[str, object]) -> dict[str, object]:
        """Return an empty result for the unused relay tool callback."""
        del name, arguments
        return {}

    relay = None
    try:
        relay = start_tool_relay(
            bridge_dir=bridge_dir,
            tools=[
                {
                    "name": "sys_session_list",
                    "description": "List Omnigent sessions.",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
            tool_executor=_executor,
            loop=asyncio.get_running_loop(),
        )
        assert relay_file.exists(), (
            "Pi-native relay did not write tool_relay.json under the persistent bridge root"
        )
        relay_info = json.loads(relay_file.read_text(encoding="utf-8"))
        assert relay_info["tools"][0]["name"] == "sys_session_list"
    finally:
        if relay is not None:
            relay.close()


@pytest.mark.asyncio
async def test_start_tool_relay_accepts_codex_native_bridge_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Relay startup accepts Codex-native's persistent bridge root.

    Codex-native reuses the Claude MCP relay but stores bridge files in
    ``~/.omnigent/codex-native`` instead of Claude's ``/tmp`` bridge
    root. A regression here logs "Failed to start comment relay" and
    leaves Codex without comment/session tools.

    :param tmp_path: Pytest temp directory used as an isolated user
        state parent.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    from omnigent.harnesses.codex_native import bridge as codex_native_bridge

    codex_root = tmp_path / ".omnigent" / "codex-native"
    monkeypatch.setattr("omnigent.harnesses.codex_native.bridge._BRIDGE_ROOT", codex_root)
    bridge_dir = codex_native_bridge.prepare_bridge_dir("conv_codex")
    relay_file = bridge_dir / claude_native_bridge._TOOL_RELAY_FILE

    async def _executor(name: str, arguments: dict[str, object]) -> dict[str, object]:
        """
        Return an empty result for the unused relay tool callback.

        :param name: Tool name, e.g. ``"list_comments"``.
        :param arguments: Tool arguments, e.g. ``{"status": "pending"}``.
        :returns: Empty tool result.
        """
        del name, arguments
        return {}

    relay = None
    try:
        relay = start_tool_relay(
            bridge_dir=bridge_dir,
            tools=[
                {
                    "name": "list_comments",
                    "description": "List comments.",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
            tool_executor=_executor,
            loop=asyncio.get_running_loop(),
        )

        assert relay_file.exists(), (
            "Codex-native relay did not write tool_relay.json under the persistent bridge root"
        )
        relay_info = json.loads(relay_file.read_text(encoding="utf-8"))
        assert relay_info["tools"][0]["name"] == "list_comments"
    finally:
        if relay is not None:
            relay.close()


@pytest.mark.asyncio
async def test_observe_tool_relay_refuses_bodies_over_one_mib(tmp_path: Path) -> None:
    """The relay is the only size limit on the curl observer hook."""
    observed: list[object] = []

    async def _observer(payload: dict[str, object]) -> None:
        observed.append(payload)

    bridge_dir = claude_native_bridge.prepare_bridge_dir("conv_limit", workspace=tmp_path)
    relay = start_tool_relay(
        bridge_dir=bridge_dir,
        tools=[],
        tool_executor=None,
        loop=asyncio.get_running_loop(),
        session_id="conv_limit",
        file_change_observer=_observer,
    )
    try:
        info = json.loads((bridge_dir / claude_native_bridge._TOOL_RELAY_FILE).read_text())
        url = httpx.URL(info["url"])
        payload = {"hook_event_name": "PostToolUse", "tool_name": "Read", "tool_input": {}}
        async with httpx.AsyncClient(timeout=10) as client:
            accepted = await client.post(
                f"{info['url']}/hook/observe-tool",
                json=payload,
                headers={"Authorization": f"Bearer {info['token']}"},
            )
        # Announce one byte over the limit; the relay must refuse without reading a body.
        reader, writer = await asyncio.open_connection(url.host, url.port)
        writer.write(
            f"POST /hook/observe-tool HTTP/1.1\r\nHost: {url.host}\r\n"
            f"Authorization: Bearer {info['token']}\r\n"
            "Content-Type: application/json\r\nContent-Length: 1048577\r\n\r\n".encode()
        )
        status_line = await asyncio.wait_for(reader.readline(), timeout=10)
        writer.close()
    finally:
        relay.close()

    assert accepted.status_code == 200
    assert status_line.split()[1] == b"400"
    assert observed == [payload]


@pytest.mark.asyncio
async def test_start_tool_relay_accepts_antigravity_native_bridge_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Relay startup accepts Antigravity-native's persistent bridge root (#1194).

    Antigravity-native reuses the Claude MCP relay but stores bridge files in
    ``~/.omnigent/antigravity-native`` (the same ``$HOME/.omnigent/<harness>``
    shape codex uses). A regression in :func:`_trusted_parent_for_bridge_dir`
    would reject the bridge dir, the relay would fail to write
    ``tool_relay.json``, and the wrapped agy would get no ``sys_*`` tools.

    :param tmp_path: Pytest temp directory used as an isolated user
        state parent.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    from omnigent.harnesses.antigravity_native import bridge as antigravity_native_bridge

    antigravity_root = tmp_path / ".omnigent" / "antigravity-native"
    monkeypatch.setattr(
        "omnigent.harnesses.antigravity_native.bridge._BRIDGE_ROOT", antigravity_root
    )
    bridge_dir = antigravity_native_bridge.prepare_bridge_dir("conv_agy")
    relay_file = bridge_dir / claude_native_bridge._TOOL_RELAY_FILE

    async def _executor(name: str, arguments: dict[str, object]) -> dict[str, object]:
        """
        Return an empty result for the unused relay tool callback.

        :param name: Tool name, e.g. ``"sys_session_list"``.
        :param arguments: Tool arguments.
        :returns: Empty tool result.
        """
        del name, arguments
        return {}

    relay = None
    try:
        relay = start_tool_relay(
            bridge_dir=bridge_dir,
            tools=[
                {
                    "name": "sys_session_create",
                    "description": "Spawn an Omnigent sub-agent session.",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
            tool_executor=_executor,
            loop=asyncio.get_running_loop(),
        )

        assert relay_file.exists(), (
            "Antigravity-native relay did not write tool_relay.json under the "
            "persistent bridge root"
        )
        relay_info = json.loads(relay_file.read_text(encoding="utf-8"))
        assert relay_info["tools"][0]["name"] == "sys_session_create"
    finally:
        if relay is not None:
            relay.close()


@pytest.mark.asyncio
async def test_start_tool_relay_accepts_opencode_native_bridge_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Relay startup accepts OpenCode-native's persistent bridge root.

    opencode-native reuses the Claude MCP relay but stores bridge files in
    ``~/.omnigent/opencode-native`` (the same ``$HOME/.omnigent/<harness>``
    shape codex/antigravity use). The missing allowlist entry made ``serve-mcp``
    crash on startup (``_ensure_secure_dir`` → "not under an allowed bridge
    root"), which opencode surfaced as ``MCP error -32000: Connection closed``
    and the wrapped opencode got no ``sys_*`` tools. Guards the regression.

    :param tmp_path: Pytest temp directory used as an isolated user state parent.
    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    from omnigent.harnesses.opencode_native import bridge as opencode_native_bridge

    opencode_root = tmp_path / ".omnigent" / "opencode-native"
    monkeypatch.setattr("omnigent.harnesses.opencode_native.bridge._BRIDGE_ROOT", opencode_root)
    bridge_dir = opencode_native_bridge.prepare_bridge_dir("conv_oc")
    relay_file = bridge_dir / claude_native_bridge._TOOL_RELAY_FILE

    async def _executor(name: str, arguments: dict[str, object]) -> dict[str, object]:
        """Return an empty result for the unused relay tool callback."""
        del name, arguments
        return {}

    relay = None
    try:
        relay = start_tool_relay(
            bridge_dir=bridge_dir,
            tools=[
                {
                    "name": "sys_session_list",
                    "description": "List Omnigent sessions.",
                    "parameters": {"type": "object", "properties": {}},
                }
            ],
            tool_executor=_executor,
            loop=asyncio.get_running_loop(),
        )
        assert relay_file.exists(), (
            "OpenCode-native relay did not write tool_relay.json under the persistent bridge root"
        )
        relay_info = json.loads(relay_file.read_text(encoding="utf-8"))
        assert relay_info["tools"][0]["name"] == "sys_session_list"
    finally:
        if relay is not None:
            relay.close()


def test_opencode_native_bridge_dir_under_custom_data_dir_is_trusted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """serve-mcp accepts an OpenCode bridge dir under a custom ``OMNIGENT_DATA_DIR``."""
    from omnigent.harnesses.opencode_native import bridge as opencode_native_bridge

    # Distinct claude root (the autouse fixture points it at ``tmp_path``).
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "claude-native"
    )
    # The root OpenCode computes when it loads under this data dir.
    monkeypatch.setattr(
        opencode_native_bridge, "_BRIDGE_ROOT", tmp_path / "data" / "opencode-native"
    )
    monkeypatch.setenv("OMNIGENT_DATA_DIR", str(tmp_path / "data"))
    bridge_dir = opencode_native_bridge.prepare_bridge_dir("conv_oc")

    assert bridge_dir.parent == tmp_path / "data" / "opencode-native"
    assert claude_native_bridge._trusted_parent_for_bridge_dir(bridge_dir) == tmp_path / "data"
    claude_native_bridge._ensure_secure_dir(bridge_dir)


@pytest.mark.asyncio
async def test_relay_close_keeps_advertisement_owned_by_newer_relay(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subprocess_bridge_root: Path,
) -> None:
    """
    Closing a superseded relay must not delete a newer relay's advertisement.

    Fork/clear/resume sessions keep the same ``bridge_id`` — hence the same
    bridge dir and ``tool_relay.json``. When a newer session starts its relay
    it overwrites the file with its own token; closing the older session's
    relay (e.g. on session delete) must recognise it no longer owns the file
    and leave it in place. Unconditional unlinking here would erase the
    still-active newer session's ``list_comments`` / ``update_comment``.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT",
        subprocess_bridge_root.parent.parent,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", subprocess_bridge_root
    )
    bridge_dir = prepare_bridge_dir("conv_shared_bridge", workspace=tmp_path)
    relay_file = bridge_dir / claude_native_bridge._TOOL_RELAY_FILE

    async def _executor(name: str, arguments: dict[str, object]) -> dict[str, object]:
        """
        Unused executor — this test only exercises advertisement lifecycle.

        :param name: Tool name (unused).
        :param arguments: Tool arguments (unused).
        :returns: Empty result dict.
        """
        del name, arguments
        return {}

    tools = [
        {
            "name": "list_comments",
            "description": "",
            "parameters": {"type": "object", "properties": {}},
        }
    ]
    loop = asyncio.get_running_loop()

    old_relay = None
    new_relay = None
    try:
        old_relay = start_tool_relay(
            bridge_dir=bridge_dir, tools=tools, tool_executor=_executor, loop=loop
        )
        old_token = json.loads(relay_file.read_text())["token"]

        # A second relay on the same bridge dir overwrites the advertisement
        # with its own token — the fork/clear/resume reuse of one bridge_id.
        new_relay = start_tool_relay(
            bridge_dir=bridge_dir, tools=tools, tool_executor=_executor, loop=loop
        )
        new_token = json.loads(relay_file.read_text())["token"]
        # Tokens are random per relay; equality would mean start_tool_relay did
        # not rebind, collapsing the two-relay premise of this test.
        assert new_token != old_token, "second relay did not rewrite the token"

        # Closing the OLD relay must NOT remove the file the NEW relay owns.
        old_relay.close()
        assert relay_file.exists(), (
            "old relay.close() deleted tool_relay.json now owned by the newer "
            "relay — the still-active session would lose its comment tools"
        )
        # The file still advertises the NEW relay, untouched by the old close.
        assert json.loads(relay_file.read_text())["token"] == new_token, (
            "old relay.close() mutated the newer relay's advertisement"
        )

        # The owning relay's close() does remove its own advertisement.
        new_relay.close()
        assert not relay_file.exists(), (
            "new relay.close() left a stale tool_relay.json after the owning relay shut down"
        )
    finally:
        # close() is safe to call twice (shutdown is idempotent once the
        # server has stopped); guarantees both sockets are released on failure.
        if old_relay is not None:
            old_relay.close()
        if new_relay is not None:
            new_relay.close()


def test_usage_from_transcript_entry_sums_context_tokens() -> None:
    """
    Context-token count must sum the three input-side fields.

    The "context tokens" exposed to web's input-composer ring is
    ``input_tokens + cache_creation_input_tokens +
    cache_read_input_tokens``. ``output_tokens`` is generated within
    the same call and does NOT count toward the next prompt's size,
    so it must be reported separately, not folded into the sum.
    """
    entry = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {
                "input_tokens": 6,
                "cache_creation_input_tokens": 22967,
                "cache_read_input_tokens": 21595,
                "output_tokens": 554,
            },
        },
    }

    usage = claude_native_bridge._usage_from_transcript_entry(entry)

    assert usage == {
        "context_tokens": 6 + 22967 + 21595,
        "input_tokens": 6,
        "output_tokens": 554,
        "cache_creation_input_tokens": 22967,
        "cache_read_input_tokens": 21595,
    }


def test_usage_from_transcript_entry_returns_none_for_non_assistant() -> None:
    """User-role entries do not carry ``message.usage``; helper returns ``None``."""
    assert (
        claude_native_bridge._usage_from_transcript_entry(
            {"type": "user", "message": {"role": "user", "content": "hi"}}
        )
        is None
    )


def test_usage_from_transcript_entry_tolerates_missing_cache_fields() -> None:
    """
    Old transcript shapes without cache_creation/cache_read still parse.

    Treats absent cache fields as zero so the helper degrades gracefully
    on transcripts written by Claude versions predating prompt caching.
    """
    entry = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {"input_tokens": 100, "output_tokens": 20},
        },
    }
    usage = claude_native_bridge._usage_from_transcript_entry(entry)
    assert usage == {"context_tokens": 100, "input_tokens": 100, "output_tokens": 20}


def test_usage_from_transcript_entry_forwards_cache_keys_for_cost() -> None:
    """
    Cache-read and cache-creation token counts must appear in the
    returned dict so ``compute_llm_cost`` can bill them at their
    cheaper per-token rates.

    Without this, cached tokens are invisible to cost computation
    and get implicitly billed at the full input rate (or not at all,
    depending on how ``input_tokens`` was populated upstream).
    """
    entry = {
        "type": "assistant",
        "message": {
            "role": "assistant",
            "content": [{"type": "text", "text": "ok"}],
            "usage": {
                "input_tokens": 50,
                "cache_creation_input_tokens": 0,
                "cache_read_input_tokens": 8000,
                "output_tokens": 200,
            },
        },
    }
    usage = claude_native_bridge._usage_from_transcript_entry(entry)
    # cache_read present, cache_creation absent (zero is omitted).
    assert usage is not None
    assert usage["cache_read_input_tokens"] == 8000
    assert "cache_creation_input_tokens" not in usage
    assert usage["input_tokens"] == 50
    assert usage["output_tokens"] == 200
    assert usage["context_tokens"] == 50 + 8000


def test_read_transcript_items_from_offset_returns_latest_usage(tmp_path: Path) -> None:
    """
    The transcript reader exposes the most recent assistant ``usage``.

    Two assistant entries are written; the last one's usage must win
    so the input-composer ring tracks the *current* prompt size, not a
    stale earlier value.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "a1",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "one"}],
                            "usage": {
                                "input_tokens": 10,
                                "cache_creation_input_tokens": 100,
                                "cache_read_input_tokens": 0,
                                "output_tokens": 5,
                            },
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "a2",
                        "message": {
                            "role": "assistant",
                            "content": [{"type": "text", "text": "two"}],
                            "usage": {
                                "input_tokens": 20,
                                "cache_creation_input_tokens": 50,
                                "cache_read_input_tokens": 200,
                                "output_tokens": 7,
                            },
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = read_transcript_items_from_offset(
        transcript_path, 0, start_line=0, agent_name="claude-native-ui"
    )

    assert result.latest_usage == {
        "context_tokens": 20 + 50 + 200,
        "input_tokens": 20,
        "output_tokens": 7,
        "cache_creation_input_tokens": 50,
        "cache_read_input_tokens": 200,
    }


def test_read_transcript_items_from_offset_latest_usage_none_when_user_only(
    tmp_path: Path,
) -> None:
    """A batch of user-only entries leaves ``latest_usage`` / ``latest_model`` as ``None``."""
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps({"type": "user", "message": {"role": "user", "content": "hi"}}) + "\n",
        encoding="utf-8",
    )

    result = read_transcript_items_from_offset(
        transcript_path, 0, start_line=0, agent_name="claude-native-ui"
    )

    assert result.latest_usage is None
    assert result.latest_model is None


def test_read_transcript_items_from_offset_returns_latest_model(
    tmp_path: Path,
) -> None:
    """
    The transcript reader exposes ``message.model`` from the latest assistant turn.

    Surfaced for diagnostics / future use; the ring's denominator now
    comes from the statusLine stdin (see
    :func:`read_claude_context_state`), not a model lookup.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "a1",
                        "message": {
                            "role": "assistant",
                            "model": "claude-sonnet-4-6",
                            "content": [{"type": "text", "text": "one"}],
                        },
                    }
                ),
                json.dumps(
                    {
                        "type": "assistant",
                        "uuid": "a2",
                        "message": {
                            "role": "assistant",
                            "model": "claude-opus-4-7",
                            "content": [{"type": "text", "text": "two"}],
                        },
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = read_transcript_items_from_offset(
        transcript_path, 0, start_line=0, agent_name="claude-native-ui"
    )

    assert result.latest_model == "claude-opus-4-7"


@pytest.mark.parametrize("initial_model", [None, "gateway-claude-model"])
def test_transcript_synthetic_error_preserves_model(
    tmp_path: Path, initial_model: str | None
) -> None:
    transcript_path = tmp_path / "session.jsonl"
    models = [initial_model, "<synthetic>"] if initial_model else ["<synthetic>"]
    transcript_path.write_text(
        "".join(
            json.dumps(
                {
                    "type": "assistant",
                    "uuid": f"a{index}",
                    "message": {
                        "role": "assistant",
                        "model": model,
                        "content": [{"type": "text", "text": "API Error: 429"}],
                    },
                }
            )
            + "\n"
            for index, model in enumerate(models)
        ),
        encoding="utf-8",
    )
    result = read_transcript_items_from_offset(
        transcript_path, 0, start_line=0, agent_name="claude-native-ui"
    )
    assert result.latest_model == initial_model
    assert result.items  # Error messages remain visible; only model metadata is ignored.


def test_read_transcript_items_surfaces_custom_title_without_an_item(
    tmp_path: Path,
) -> None:
    """
    A ``/rename`` record surfaces on ``latest_custom_title`` and renders nothing.

    Claude writes the operator's title as a ``custom-title`` metadata
    record carrying no ``message``, so it must not become a conversation
    item — the forwarder mirrors it onto the session title instead.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "user",
                        "uuid": "u1",
                        "message": {"role": "user", "content": "hi"},
                    }
                ),
                json.dumps(
                    {
                        "type": "custom-title",
                        "customTitle": "auth-refactor",
                        "sessionId": "s1",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = read_transcript_items_from_offset(
        transcript_path, 0, start_line=0, agent_name="claude-native-ui"
    )

    assert result.latest_custom_title == "auth-refactor"
    # The rename record itself is metadata, not a user/assistant bubble.
    assert [item.item_type for item in result.items] == ["message"]


def test_read_transcript_items_custom_title_last_write_wins(tmp_path: Path) -> None:
    """Renaming twice in one window leaves the most recent title."""
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps({"type": "custom-title", "customTitle": "first", "sessionId": "s1"}),
                json.dumps({"type": "custom-title", "customTitle": "second", "sessionId": "s1"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = read_transcript_items_from_offset(
        transcript_path, 0, start_line=0, agent_name="claude-native-ui"
    )

    assert result.latest_custom_title == "second"


def test_read_transcript_items_ignores_ai_title_and_blank_custom_title(
    tmp_path: Path,
) -> None:
    """
    Claude's own ``aiTitle`` and a blank ``customTitle`` are both ignored.

    Omnigent runs its own background titler, so forwarding Claude's
    generated title would put two auto-titlers in a fight over one field;
    only an explicit ``/rename`` propagates.
    """
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        "\n".join(
            [
                json.dumps(
                    {
                        "type": "ai-title",
                        "aiTitle": "Generated summary of the session",
                        "sessionId": "s1",
                    }
                ),
                json.dumps({"type": "custom-title", "customTitle": "   ", "sessionId": "s1"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    result = read_transcript_items_from_offset(
        transcript_path, 0, start_line=0, agent_name="claude-native-ui"
    )

    assert result.latest_custom_title is None
    assert result.items == []


def test_read_transcript_items_since_surfaces_custom_title(tmp_path: Path) -> None:
    """The legacy line-cursor reader surfaces the rename too."""
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text(
        json.dumps({"type": "custom-title", "customTitle": "auth-refactor", "sessionId": "s1"})
        + "\n",
        encoding="utf-8",
    )

    result = claude_native_bridge.read_transcript_items_since_with_position(
        transcript_path, 0, agent_name="claude-native-ui"
    )

    assert result.latest_custom_title == "auth-refactor"


def test_read_claude_context_state_returns_parsed_payload(tmp_path: Path) -> None:
    """
    ``context.json`` round-trips into a dict with both fields.

    The statusLine wrapper writes this file every Claude Code render
    tick; the forwarder reads it on each poll to drive the ring.
    Drift here silently breaks the ring on every claude-native chat.
    """
    bridge_dir = tmp_path
    payload = {
        "context_window_size": 1_000_000,
        "current_usage": {
            "input_tokens": 6,
            "cache_creation_input_tokens": 22967,
            "cache_read_input_tokens": 21595,
            "output_tokens": 554,
        },
    }
    (bridge_dir / "context.json").write_text(json.dumps(payload), encoding="utf-8")

    state = claude_native_bridge.read_claude_context_state(bridge_dir)

    assert state is not None
    assert state["context_window_size"] == 1_000_000
    assert state["current_usage"]["input_tokens"] == 6


def test_read_claude_context_state_returns_none_when_missing(tmp_path: Path) -> None:
    """A missing context.json must not raise — forwarder treats as no update."""
    assert claude_native_bridge.read_claude_context_state(tmp_path) is None


def test_read_claude_context_state_rejects_non_positive_window(tmp_path: Path) -> None:
    """
    A non-positive ``context_window_size`` is dropped.

    Defends the ring's denominator: zero would NaN the math, negative
    would render a backwards arc. Either is worse than no update.
    """
    bridge_dir = tmp_path
    (bridge_dir / "context.json").write_text(
        json.dumps({"context_window_size": 0}), encoding="utf-8"
    )
    assert claude_native_bridge.read_claude_context_state(bridge_dir) is None


def test_read_user_status_line_command_returns_string(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The user's global statusLine.command is returned for chaining.

    The wrapper invokes it post-capture so claude-hud / the user's
    custom status bar still renders for omnigent-launched sessions.
    """
    fake_home = tmp_path
    settings = fake_home / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(
        json.dumps({"statusLine": {"type": "command", "command": "bun run hud"}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(claude_native_bridge, "_USER_CLAUDE_SETTINGS_PATH", settings)

    assert claude_native_bridge.read_user_status_line_command() == "bun run hud"


def test_read_user_status_line_command_returns_none_when_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No global statusLine → chain is omitted; wrapper prints nothing extra."""
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"model": "opus"}), encoding="utf-8")
    monkeypatch.setattr(claude_native_bridge, "_USER_CLAUDE_SETTINGS_PATH", settings)
    assert claude_native_bridge.read_user_status_line_command() is None


@pytest.mark.parametrize("effort", sorted(CLAUDE_EFFORTS))
def test_read_user_effort_level_returns_configured_level(
    effort: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A recognized ``effortLevel`` is returned, to stamp on the session row."""
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"effortLevel": effort}), encoding="utf-8")
    monkeypatch.setattr(claude_native_bridge, "_USER_CLAUDE_SETTINGS_PATH", settings)
    assert claude_native_bridge.read_user_effort_level() == effort


def test_read_user_effort_level_returns_none_when_unset(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """No ``effortLevel`` → None, so creation omits reasoning_effort entirely."""
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"model": "opus"}), encoding="utf-8")
    monkeypatch.setattr(claude_native_bridge, "_USER_CLAUDE_SETTINGS_PATH", settings)
    assert claude_native_bridge.read_user_effort_level() is None


def test_read_user_effort_level_rejects_unrecognized_value(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An unrecognized value is treated as unset (fail-soft, so launch never 400s)."""
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"effortLevel": "ultra"}), encoding="utf-8")
    monkeypatch.setattr(claude_native_bridge, "_USER_CLAUDE_SETTINGS_PATH", settings)
    assert claude_native_bridge.read_user_effort_level() is None


def test_read_user_effort_level_returns_none_when_settings_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Missing settings.json → None; absence of config must not raise."""
    missing = tmp_path / "does-not-exist" / "settings.json"
    monkeypatch.setattr(claude_native_bridge, "_USER_CLAUDE_SETTINGS_PATH", missing)
    assert claude_native_bridge.read_user_effort_level() is None


@pytest.mark.parametrize(
    ("claude_args", "expected"),
    [
        (("--effort", "xhigh"), "xhigh"),
        (("--effort=max",), "max"),
        (("--effort", "low", "--model", "opus", "--effort", "xhigh"), "xhigh"),
        (("--model", "opus"), "high"),
        (("--effort", "ultra"), "high"),
        (("--effort", "xhigh", "--effort", "ultra"), "high"),
        (("--effort", "low", "--effort="), "low"),
        (("--effort", "low", "--effort", "--verbose"), "low"),
        (("--effort", "XHIGH"), "xhigh"),
        (("--effort", " max\n"), "max"),
        (("--effort", "low", "--effort", " "), "high"),
    ],
)
def test_resolve_launch_effort_level_prefers_passed_effort(
    claude_args: tuple[str, ...],
    expected: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A valid pass-through ``--effort`` wins over settings.json's ``effortLevel``.

    Claude falls back to the wrapper's invocation ``effortLevel`` when the last
    ``--effort`` is malformed, so it must carry exactly the effort read from the args.
    """
    settings = tmp_path / "settings.json"
    settings.write_text(json.dumps({"effortLevel": "high"}), encoding="utf-8")
    monkeypatch.setattr(claude_native_bridge, "_USER_CLAUDE_SETTINGS_PATH", settings)
    assert claude_native_bridge.resolve_launch_effort_level(claude_args) == expected
    invocation = _load_invocation_settings(augment_claude_args(claude_args, bridge_dir=tmp_path))
    settings.unlink()
    passed_effort = claude_native_bridge.resolve_launch_effort_level(claude_args)
    assert passed_effort in (None, expected)
    assert invocation.get("effortLevel") == passed_effort


# ---------------------------------------------------------------------------
# launch_model storage and retrieval
# ---------------------------------------------------------------------------


def test_prepare_bridge_dir_stores_launch_model(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``launch_model`` is persisted in bridge.json when provided."""
    root = tmp_path / "root"
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", root)

    bridge_dir = prepare_bridge_dir(
        "conv_abc",
        workspace=tmp_path,
        launch_model="databricks-claude-opus-4-7",
    )
    config = json.loads((bridge_dir / "bridge.json").read_text(encoding="utf-8"))
    assert config["launch_model"] == "databricks-claude-opus-4-7"


def test_prepare_bridge_dir_omits_launch_model_when_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``launch_model`` key is absent from bridge.json when not provided."""
    root = tmp_path / "root"
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", root)

    bridge_dir = prepare_bridge_dir(
        "conv_abc",
        workspace=tmp_path,
    )
    config = json.loads((bridge_dir / "bridge.json").read_text(encoding="utf-8"))
    assert "launch_model" not in config


def test_read_launch_model_returns_stored_value(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``read_launch_model`` round-trips the value stored by ``prepare_bridge_dir``."""
    root = tmp_path / "root"
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", root)

    bridge_dir = prepare_bridge_dir(
        "conv_abc",
        workspace=tmp_path,
        launch_model="databricks-claude-sonnet-4-6",
    )
    assert read_launch_model(bridge_dir) == "databricks-claude-sonnet-4-6"


def test_read_launch_model_returns_none_when_absent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``read_launch_model`` returns ``None`` when no launch model was stored."""
    root = tmp_path / "root"
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", root)

    bridge_dir = prepare_bridge_dir(
        "conv_abc",
        workspace=tmp_path,
    )
    assert read_launch_model(bridge_dir) is None


def test_read_launch_model_returns_none_for_missing_bridge_dir(
    tmp_path: Path,
) -> None:
    """``read_launch_model`` returns ``None`` for a nonexistent bridge dir."""
    assert read_launch_model(tmp_path / "nonexistent") is None


def test_model_env_round_trips_the_launch_vocabulary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runner reads the alias pinning from here, not from its own env."""
    from omnigent.harnesses.claude_native.bridge import read_model_env

    root = tmp_path / "root"
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", root)

    bridge_dir = prepare_bridge_dir(
        "conv_abc",
        workspace=tmp_path,
        launch_model="databricks-claude-opus-4-8",
        launch_env={
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-4-8",
            "ANTHROPIC_CUSTOM_MODEL_OPTION": "databricks-claude-sonnet-5",
            # Unrelated launch env must not be persisted.
            "ANTHROPIC_BASE_URL": "https://example.invalid",
        },
    )
    assert read_model_env(bridge_dir) == {
        "ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-4-8",
        "ANTHROPIC_CUSTOM_MODEL_OPTION": "databricks-claude-sonnet-5",
    }


def test_record_model_vocabulary_backfills_a_runner_prepared_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The runner path records the vocabulary AFTER preparing the bridge.

    The runner prepares the bridge before it resolves the provider config,
    so the pins and launch model land via a second write — and must read
    back exactly as the CLI path's prepare-time record does.
    """
    from omnigent.harnesses.claude_native.bridge import (
        read_launch_model,
        read_model_env,
        record_model_vocabulary,
    )

    root = tmp_path / "root"
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", root)

    bridge_dir = prepare_bridge_dir("conv_abc", workspace=tmp_path)
    assert read_model_env(bridge_dir) == {}

    record_model_vocabulary(
        bridge_dir,
        launch_env={
            "ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-4-8",
            "ANTHROPIC_BASE_URL": "https://example.invalid",
        },
        launch_model="databricks-claude-opus-4-8",
    )
    assert read_model_env(bridge_dir) == {
        "ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-4-8",
    }
    assert read_launch_model(bridge_dir) == "databricks-claude-opus-4-8"

    # A bare subscription launch records nothing and disturbs nothing.
    record_model_vocabulary(bridge_dir, launch_env=None, launch_model=None)
    assert read_model_env(bridge_dir) == {
        "ANTHROPIC_DEFAULT_OPUS_MODEL": "databricks-claude-opus-4-8",
    }


def test_record_model_vocabulary_never_materializes_an_unprepared_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Recording is a no-op until a prepared bridge config exists.

    A model-options listing can race terminal creation; writing vocabulary
    into a nonexistent bridge would materialize an incomplete dir with no
    owner.pid, which orphan pruning then skips forever.
    """
    from omnigent.harnesses.claude_native.bridge import (
        bridge_dir_for_bridge_id,
        record_model_vocabulary,
    )

    root = tmp_path / "root"
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", root)

    bridge_dir = bridge_dir_for_bridge_id("conv_unprepared")
    record_model_vocabulary(
        bridge_dir,
        launch_env=None,
        launch_model=None,
        picker_values=["system.ai.glm-5-3"],
    )
    assert not bridge_dir.exists()


def test_picker_values_round_trip_from_either_launch_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The pane's ``/model`` vocabulary includes the picker the launch saw.

    A workspace-managed picker lists models of no Claude family, which no
    alias pin spells, so the routed and mid-session switch paths translate
    against these rows.
    """
    from omnigent.harnesses.claude_native.bridge import (
        read_model_picker_values,
        record_model_vocabulary,
    )

    root = tmp_path / "root"
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", root)

    bridge_dir = prepare_bridge_dir(
        "conv_abc",
        workspace=tmp_path,
        picker_values=["system.ai.claude-opus-4-8[1m]", "system.ai.glm-5-3"],
    )
    assert read_model_picker_values(bridge_dir) == [
        "system.ai.claude-opus-4-8[1m]",
        "system.ai.glm-5-3",
    ]

    # The runner path records the same values after preparing the bridge.
    bridge_dir = prepare_bridge_dir("conv_def", workspace=tmp_path)
    assert read_model_picker_values(bridge_dir) == []
    record_model_vocabulary(
        bridge_dir,
        launch_env=None,
        launch_model=None,
        picker_values=["system.ai.glm-5-3"],
    )
    assert read_model_picker_values(bridge_dir) == ["system.ai.glm-5-3"]
    # A launch that learned no catalog leaves the recorded picker alone.
    record_model_vocabulary(bridge_dir, launch_env=None, launch_model=None)
    assert read_model_picker_values(bridge_dir) == ["system.ai.glm-5-3"]
    record_model_vocabulary(bridge_dir, launch_env=None, launch_model=None, picker_values=[])
    assert read_model_picker_values(bridge_dir) == []
    assert read_model_picker_values(tmp_path / "nonexistent") == []


def test_model_env_is_empty_without_a_ucode_launch(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.harnesses.claude_native.bridge import read_model_env

    root = tmp_path / "root"
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", root)

    bridge_dir = prepare_bridge_dir("conv_abc", workspace=tmp_path)
    assert read_model_env(bridge_dir) == {}
    assert read_model_env(tmp_path / "nonexistent") == {}


# ── _hook_record_from_jsonl_record: task/todo event parsing ──────────────────


def _make_jsonl_record(
    payload: dict[str, Any],
    *,
    line_number: int = 1,
) -> _JsonlRecord:
    """
    Build a ``_JsonlRecord`` wrapping ``payload`` in the hook JSONL envelope.

    :param payload: Hook payload dict (written under the ``payload`` key).
    :param line_number: Synthetic line number for the record.
    :returns: A ``_JsonlRecord`` with correct byte offsets and encoded text.
    """
    text = json.dumps({"payload": payload}) + "\n"
    return _JsonlRecord(
        line_number=line_number,
        byte_offset=0,
        next_byte_offset=len(text.encode()),
        text=text,
    )


def test_hook_record_parses_todo_write_todos() -> None:
    """
    ``PostToolUse/TodoWrite`` → ``record.todos`` is the items list.

    This fails if the ``tool_input.todos`` extraction path is broken or
    the dict-only filter is removed (non-dict entries would leak through).
    """
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "PostToolUse",
                "tool_name": "TodoWrite",
                "tool_input": {
                    "todos": [
                        {
                            "content": "Fix bug",
                            "status": "in_progress",
                            "activeForm": "Fixing bug",
                        },
                        "not-a-dict",  # must be filtered out
                    ],
                },
            }
        )
    )
    assert record.event_name == "PostToolUse"
    # Only the dict entry survives; the string is dropped.
    assert record.todos == [
        {"content": "Fix bug", "status": "in_progress", "activeForm": "Fixing bug"}
    ]
    assert record.task_id is None
    assert record.task_status is None


def test_hook_record_parses_task_update() -> None:
    """
    ``PostToolUse/TaskUpdate`` → ``record.task_id`` and ``record.task_status``.

    This fails if the ``taskId``/``status`` extraction from
    ``tool_input`` is broken or if the field names change.
    """
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "PostToolUse",
                "tool_name": "TaskUpdate",
                "tool_input": {"taskId": "42", "status": "in_progress"},
            }
        )
    )
    assert record.event_name == "PostToolUse"
    assert record.task_id == "42"
    assert record.task_status == "in_progress"
    assert record.todos is None


def test_hook_record_parses_task_created() -> None:
    """
    ``TaskCreated`` → ``task_id``, ``task_subject``, ``task_status == "pending"``.

    This fails if the field names change or the hardcoded "pending"
    assignment is removed.
    """
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "TaskCreated",
                "task_id": "7",
                "task_subject": "Write integration tests",
            }
        )
    )
    assert record.event_name == "TaskCreated"
    assert record.task_id == "7"
    assert record.task_subject == "Write integration tests"
    # TaskCreated always sets status to "pending" regardless of payload.
    assert record.task_status == "pending"
    assert record.todos is None


def test_hook_record_parses_task_completed() -> None:
    """
    ``TaskCompleted`` → ``task_id``, ``task_status == "completed"``.

    This fails if the hardcoded "completed" assignment is removed or if
    task_id extraction from the payload breaks.
    """
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "TaskCompleted",
                "task_id": "7",
            }
        )
    )
    assert record.event_name == "TaskCompleted"
    assert record.task_id == "7"
    assert record.task_status == "completed"
    assert record.task_subject is None


def test_hook_record_task_created_with_int_task_id_gives_none() -> None:
    """
    Malformed ``TaskCreated`` with a numeric ``task_id`` → ``task_id`` is ``None``.

    Ensures the ``isinstance(raw_task_id, str)`` guard prevents integer ids
    from leaking into the accumulation maps (which key by str).
    """
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "TaskCreated",
                "task_id": 99,  # int, not str
                "task_subject": "Some task",
            }
        )
    )
    assert record.task_id is None
    assert record.task_subject == "Some task"
    # task_status is still set even when task_id is absent.
    assert record.task_status == "pending"


def test_hook_record_task_update_with_missing_task_id_gives_none() -> None:
    """
    ``PostToolUse/TaskUpdate`` with no ``taskId`` → ``task_id`` is ``None``.

    Ensures the forwarder safely ignores updates for tasks whose id
    cannot be extracted (they would silently create orphaned map entries
    if the None guard were absent).
    """
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "PostToolUse",
                "tool_name": "TaskUpdate",
                "tool_input": {"status": "completed"},  # taskId missing
            }
        )
    )
    assert record.task_id is None
    assert record.task_status == "completed"


def test_hook_record_todo_write_with_non_list_todos_gives_none() -> None:
    """
    ``PostToolUse/TodoWrite`` with ``tool_input.todos`` as a non-list → ``todos`` is ``None``.

    Protects against forwarder crashing when a malformed hook payload
    arrives with an unexpected ``todos`` shape.
    """
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "PostToolUse",
                "tool_name": "TodoWrite",
                "tool_input": {"todos": "not-a-list"},
            }
        )
    )
    assert record.todos is None


def test_hook_record_parses_stop_failure_reason() -> None:
    """``StopFailure`` keeps its error category and ``error_details`` text."""
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "StopFailure",
                "error": " server_error ",
                "error_details": "API Error: 500 " + "x" * 5000,
            }
        )
    )
    assert record.failure_category == "server_error"
    assert record.failure_message is not None
    assert record.failure_message.startswith("API Error: 500 x")
    assert len(record.failure_message) == 4000


def test_hook_record_failure_fields_none_when_blank_or_not_stop_failure() -> None:
    """Blank, non-string, or non-``StopFailure`` fields are not a failure reason."""
    blank = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {"hook_event_name": "StopFailure", "error": "  ", "last_assistant_message": 7}
        )
    )
    assert blank.failure_category is None
    assert blank.failure_message is None
    stop = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {"hook_event_name": "Stop", "error": "rate_limit", "last_assistant_message": "done"}
        )
    )
    assert stop.failure_category is None
    assert stop.failure_message is None


def test_hook_record_stop_failure_message_gets_web_chat_guidance() -> None:
    """The failure card rewrites dead-end CLI remedies in ``error_details``."""
    overflow = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {"hook_event_name": "StopFailure", "error_details": "Prompt is too long"}
        )
    )
    assert overflow.failure_message is not None
    assert overflow.failure_message.startswith("Context limit reached")
    login = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "StopFailure",
                "error": "authentication_failed",
                "error_details": "Login expired · Please run /login",
            }
        )
    )
    assert login.failure_message is not None
    assert login.failure_message.startswith("Login expired · Please run /login\n\n")
    assert "omni setup" in login.failure_message


def test_hook_record_stop_failure_output_limit_details_are_rewritten() -> None:
    """The output-token-limit constant in ``error_details`` becomes the same guidance."""
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "StopFailure",
                "error": "max_output_tokens",
                "error_details": _RAW_OUTPUT_LIMIT_ERROR,
            }
        )
    )
    assert record.failure_category == "max_output_tokens"
    assert record.failure_message is not None
    assert record.failure_message.startswith("Output limit reached")
    assert "CLAUDE_CODE_MAX_OUTPUT_TOKENS" not in record.failure_message


@pytest.mark.parametrize(
    ("text", "code", "starts_with"),
    [
        # Claude's own refusal before any model call: no StopFailure hook follows.
        ("Prompt is too long", "context_length_exceeded", "Context limit reached"),
        ("Login expired · Please run /login", "native_turn_error", "Login expired"),
        (
            "Please run /login · API Error: 403 Endpoint example-model has a rate limit set to 0.",
            "model_endpoint_disabled",
            "Please run /login · API Error: 403",
        ),
        (
            'Please run /login · API Error: 403 Budget "example" has reached its limit of $1.',
            "native_turn_error",
            "Please run /login · API Error: 403 Budget",
        ),
        (
            "Please run /login · API Error: 429 rate limit exceeded",
            "native_turn_error",
            "Please run /login · API Error: 429",
        ),
        (
            "Please run /login · API Error: 503 Service Unavailable",
            "native_turn_error",
            "Please run /login · API Error: 503",
        ),
        ("API Error: 500 upstream failed", "native_turn_error", "API Error: 500 upstream failed"),
    ],
)
def test_program_status_turn_error_matches_stop_failure_guidance(
    text: str, code: str, starts_with: str
) -> None:
    """A terminal-status error reads like the same error from ``StopFailure``."""
    hook = _hook_record_from_jsonl_record(
        _make_jsonl_record({"hook_event_name": "StopFailure", "error_details": text})
    )
    assert program_status_turn_error(text) == (code, hook.failure_message)
    assert program_status_turn_error(text)[1].startswith(starts_with)


def test_hook_record_stop_failure_login_guidance_in_managed_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The failure card's remedy follows the host kind like the transcript's."""
    monkeypatch.setenv("IS_SANDBOX", "1")
    login = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "StopFailure",
                "error": "authentication_failed",
                "error_details": "Login expired · Please run /login",
            }
        )
    )
    assert login.failure_message is not None
    assert login.failure_message.startswith("Login expired · Please run /login\n\n")
    assert "omni setup" not in login.failure_message
    assert "credentials at launch" in login.failure_message
    assert "new session" in login.failure_message
    assert "if sign-in still fails" in login.failure_message
    assert "sandbox administrator" in login.failure_message
    assert "refresh its credentials" in login.failure_message


def test_hook_record_stop_failure_last_assistant_message_not_used() -> None:
    """``last_assistant_message`` alone does not populate ``failure_message``."""
    # Production bug: a session's previous turn prose appeared as the error
    # because last_assistant_message can hold prose when the failure fires
    # before any new output.
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "StopFailure",
                "error": "invalid_request",
                "last_assistant_message": (
                    "The wait fired. Checking when the integration command exited"
                ),
            }
        )
    )
    assert record.failure_category == "invalid_request"
    assert record.failure_message is None


# ── stop_hook_seen_since: subagent filtering ─────────────────────────


@pytest.mark.parametrize("event_name", ["Stop", "StopFailure"])
@pytest.mark.parametrize("transcript_kind", ["subagent", "ordinary", "omitted"])
def test_stop_hook_seen_since_ignores_subagent_stop(
    tmp_path: Path, event_name: str, transcript_kind: str
) -> None:
    """
    ``stop_hook_seen_since`` must skip subagent ``Stop`` events.

    When a Claude Code subagent (spawned via the Agent tool) finishes,
    its ``Stop`` hook lands in the same ``hooks.jsonl`` as the parent's.
    The subagent's ``transcript_path`` contains a ``subagents/``
    component — ``stop_hook_seen_since`` uses this to distinguish it
    from a parent stop. Without this filter, the tmux message injection
    path prematurely considers the parent turn complete.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")
    subagent_transcript = tmp_path / "session" / "subagents" / "agent-abc.jsonl"
    subagent_transcript.parent.mkdir(parents=True, exist_ok=True)
    subagent_transcript.write_text("", encoding="utf-8")

    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "parent",
            "transcript_path": str(transcript_path),
        },
    )
    cursor = 1
    child: dict[str, Any] = {"hook_event_name": event_name, "session_id": "subagent"}
    if transcript_kind != "omitted":
        child["transcript_path"] = str(
            subagent_transcript if transcript_kind == "subagent" else tmp_path / "child.jsonl"
        )
    # A foreign native session remains a child without a distinctive path.
    record_hook_event(
        bridge_dir,
        child,
    )
    assert not stop_hook_seen_since(bridge_dir, cursor)

    # Parent Stop — must be detected.
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "Stop",
            "session_id": "parent",
            "transcript_path": str(transcript_path),
        },
    )
    assert stop_hook_seen_since(bridge_dir, cursor)


def test_stop_hook_seen_since_skips_in_process_subagent_stop(tmp_path: Path) -> None:
    """
    ``stop_hook_seen_since`` must skip a stop carrying ``agent_id``.

    In-process subagents fire ``Stop`` / ``StopFailure`` with the parent's
    session id and transcript path; only ``agent_id`` identifies them.
    """
    bridge_dir = tmp_path / "bridge"
    transcript_path = tmp_path / "session.jsonl"
    transcript_path.write_text("", encoding="utf-8")

    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "parent",
            "transcript_path": str(transcript_path),
        },
    )
    cursor = 1
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "StopFailure",
            "session_id": "parent",
            "transcript_path": str(transcript_path),
            "agent_id": "a4892977eed616593",
        },
    )
    assert not stop_hook_seen_since(bridge_dir, cursor)

    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "Stop",
            "session_id": "parent",
            "transcript_path": str(transcript_path),
        },
    )
    assert stop_hook_seen_since(bridge_dir, cursor)


def test_stop_hook_seen_since_detects_stop_without_transcript_path(
    tmp_path: Path,
) -> None:
    """
    ``stop_hook_seen_since`` treats ``Stop`` without a transcript path as a parent event.

    If a hook payload omits ``transcript_path`` (unusual but possible),
    the conservative default is to treat it as a parent event so the
    turn-complete signal is not lost.
    """
    bridge_dir = tmp_path / "bridge"
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "parent",
        },
    )
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "Stop",
            "session_id": "parent",
        },
    )
    assert stop_hook_seen_since(bridge_dir, 1)


# ── ensure_claude_workspace_trusted ────────────────────


def _redirect_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> Path:
    """
    Point ``Path.home()`` (and thus ``~/.claude.json``) at a temp dir.

    ``Path.home()`` resolves ``~`` via ``$HOME`` on POSIX, so setting the
    env var redirects the helper's reads/writes to *home* without
    patching any production internals.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param home: Temp directory to use as the fake home, e.g.
        ``tmp_path / "home"``.
    :returns: The ``.claude.json`` path inside *home*.
    """
    home.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("HOME", str(home))
    # Inherited selectors would move Claude's global config elsewhere.
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_CUSTOM_OAUTH_URL", raising=False)
    assert Path.home() == home  # guards against env-resolution surprises
    return home / ".claude.json"


def test_ensure_trusted_keys_projects_with_forward_slashes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The ``projects`` key is the POSIX-form resolved path Claude Code writes.

    On Windows ``str()`` yields backslashes, which Claude Code never writes, so
    the trust gate would miss. ``as_posix()`` makes the key match on every host.
    """
    config_path = _redirect_home(monkeypatch, tmp_path / "home")
    workspace = tmp_path / "worktrees" / "feature-y"
    workspace.mkdir(parents=True)

    ensure_claude_workspace_trusted(workspace)

    projects = json.loads(config_path.read_text())["projects"]
    expected_key = workspace.resolve().as_posix()
    assert expected_key in projects
    assert projects[expected_key]["hasTrustDialogAccepted"] is True
    assert not any("\\" in key for key in projects)


def test_ensure_trusted_creates_config_when_missing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A fresh host (no ``~/.claude.json``) gets both first-run gates set.

    This is the core workspace-trust case: an ``omnigent host`` machine that
    has never run Claude interactively. The global onboarding gate and the
    workspace and added-directory trust gates must be pre-accepted so Claude
    does not block on its TUI prompts.
    """
    config_path = _redirect_home(monkeypatch, tmp_path / "home")
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "bridge"
    )
    workspace = tmp_path / "worktrees" / "feature-x"
    workspace.mkdir(parents=True)
    added_dir = tmp_path / "bridge" / "session-a" / "agent-skills"
    added_dir.mkdir(parents=True)
    (tmp_path / "bridge-link").symlink_to(tmp_path / "bridge", target_is_directory=True)

    ensure_claude_workspace_trusted(
        workspace, added_dirs=(tmp_path / "bridge-link" / "session-a" / "agent-skills",)
    )

    data = json.loads(config_path.read_text())
    # Global onboarding gate — without this Claude shows the theme/login
    # flow on a never-onboarded machine.
    assert data["hasCompletedOnboarding"] is True
    # Declined auto-mode default question — without this Claude asks "Make
    # auto mode your default permission mode?" when settings pin another mode.
    assert data["hasSeenAutoDefaultNudge"] is True
    # Declined fullscreen-renderer offer — without this Claude asks "Try the new
    # fullscreen renderer?" with "Yes, try it" pre-selected.
    assert data["fullscreenUpsellSeenCount"] == 3
    # Per-directory trust gate, keyed by the RESOLVED absolute path —
    # without this Claude shows "Do you trust the files in this folder?".
    assert data["projects"][str(workspace.resolve())]["hasTrustDialogAccepted"] is True
    # Without this Claude 2.1.326+ asks "Adding a new directory", and Escape exits.
    # The overlay is trusted through the resolved bridge root.
    bridge_root = (tmp_path / "bridge").resolve()
    assert data["projects"][str(bridge_root)]["hasTrustDialogAccepted"] is True
    assert str(added_dir.resolve()) not in data["projects"]
    assert str(tmp_path / "bridge-link") not in data["projects"]


def test_ensure_trusted_bridge_root_entry_serves_every_session(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A second session's overlay under the trusted bridge root writes nothing.

    Without a per-session write there is no new entry for a concurrent rewrite
    of the config to drop, and the config stops growing by one entry per session.
    An added directory outside the bridge root keeps its own entry.
    """
    config_path = _redirect_home(monkeypatch, tmp_path / "home")
    bridge_root = tmp_path / "bridge"
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", bridge_root)
    workspace = tmp_path / "repo"
    workspace.mkdir()
    first, second = (bridge_root / name / "agent-skills" for name in ("session-a", "session-b"))
    first.mkdir(parents=True)
    second.mkdir(parents=True)

    ensure_claude_workspace_trusted(workspace, added_dirs=(first,))
    before = config_path.read_bytes()
    ensure_claude_workspace_trusted(workspace, added_dirs=(second,))

    assert config_path.read_bytes() == before
    assert set(json.loads(before)["projects"]) == {
        str(workspace.resolve()),
        str(bridge_root.resolve()),
    }

    outside = tmp_path / "shared-skills"
    outside.mkdir()
    ensure_claude_workspace_trusted(workspace, added_dirs=(outside,))

    projects = json.loads(config_path.read_text())["projects"]
    assert projects[str(outside.resolve())]["hasTrustDialogAccepted"] is True


def test_ensure_trusted_declines_auto_default_question_for_onboarded_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An onboarded, trusted config gains only the auto-mode default answer.

    Claude Code asks "Make auto mode your default permission mode?" at
    startup until this key is set, and its pre-selected "Yes" rewrites the
    user's default mode. Declining it writes only ``hasSeenAutoDefaultNudge``,
    so seeding must leave every other key, including the user's mode, alone.
    """
    config_path = _redirect_home(monkeypatch, tmp_path / "home")
    workspace = tmp_path / "repo"
    workspace.mkdir()
    existing = {
        "oauthAccount": {"emailAddress": "user@example.com"},
        "hasCompletedOnboarding": True,
        "projects": {str(workspace.resolve()): {"hasTrustDialogAccepted": True}},
    }
    config_path.write_text(json.dumps(existing))

    ensure_claude_workspace_trusted(workspace)

    assert json.loads(config_path.read_text()) == {
        **existing,
        "hasSeenAutoDefaultNudge": True,
        "fullscreenUpsellSeenCount": 3,
    }


@pytest.mark.parametrize(("existing_count", "expected_count"), [(1, 3), (7, 7), ("x", 3)])
def test_ensure_trusted_declines_fullscreen_upsell(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    existing_count: object,
    expected_count: int,
) -> None:
    """
    The fullscreen-renderer offer's seen count is raised to its cap, never lowered.
    """
    config_path = _redirect_home(monkeypatch, tmp_path / "home")
    workspace = tmp_path / "repo"
    workspace.mkdir()
    config_path.write_text(json.dumps({"fullscreenUpsellSeenCount": existing_count}))

    ensure_claude_workspace_trusted(workspace)

    assert json.loads(config_path.read_text())["fullscreenUpsellSeenCount"] == expected_count


def test_ensure_trusted_preserves_existing_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Seeding adds only the gates; all other config is preserved.

    The file holds the user's OAuth account, MCP config, and per-project
    history. Clobbering any of it would be a regression, so this asserts
    an unrelated top-level key and a sibling project entry survive
    untouched while the new workspace's trust gate is added.
    """
    config_path = _redirect_home(monkeypatch, tmp_path / "home")
    other_workspace = tmp_path / "repo"
    other_workspace.mkdir()
    existing = {
        "oauthAccount": {"emailAddress": "user@example.com"},
        "hasCompletedOnboarding": True,
        "projects": {
            str(other_workspace.resolve()): {
                "hasTrustDialogAccepted": True,
                "lastSessionId": "sess_existing",
            },
        },
    }
    config_path.write_text(json.dumps(existing))

    workspace = tmp_path / "worktrees" / "feature-y"
    workspace.mkdir(parents=True)
    ensure_claude_workspace_trusted(workspace)

    data = json.loads(config_path.read_text())
    # Unrelated top-level state survives — proves we merge, not overwrite.
    assert data["oauthAccount"] == {"emailAddress": "user@example.com"}
    # The pre-existing sibling project is untouched, including its own
    # non-trust keys (a naive ``projects = {key: {...}}`` would drop it).
    assert data["projects"][str(other_workspace.resolve())] == {
        "hasTrustDialogAccepted": True,
        "lastSessionId": "sess_existing",
    }
    # The new workspace's trust gate was added alongside it.
    assert data["projects"][str(workspace.resolve())]["hasTrustDialogAccepted"] is True


def test_ensure_trusted_idempotent_does_not_rewrite(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    When every gate is already set, the file is left byte-for-byte alone.

    The seed file is written in compact form; the helper's writer uses
    two-space indentation. So if the ``if not changed: return`` short-
    circuit were removed, the file would be reformatted and the bytes
    would differ — this test would then fail, proving it guards the
    no-op path (not merely that the values end up correct).
    """
    config_path = _redirect_home(monkeypatch, tmp_path / "home")
    bridge_root = tmp_path / "bridge"
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", bridge_root)
    workspace = tmp_path / "worktrees" / "feature-z"
    workspace.mkdir(parents=True)
    added_dir = bridge_root / "session-a" / "agent-skills"
    added_dir.mkdir(parents=True)
    already = {
        "hasCompletedOnboarding": True,
        "hasSeenAutoDefaultNudge": True,
        "fullscreenUpsellSeenCount": 3,
        "projects": {
            str(workspace.resolve()): {"hasTrustDialogAccepted": True},
            str(bridge_root.resolve()): {"hasTrustDialogAccepted": True},
        },
    }
    # Compact, no indentation — distinct from the helper's indent=2 output.
    config_path.write_text(json.dumps(already, separators=(",", ":")))
    before = config_path.read_bytes()

    ensure_claude_workspace_trusted(workspace, added_dirs=(added_dir,))

    # Byte-identical → the helper detected no change and never wrote.
    assert config_path.read_bytes() == before


@pytest.mark.parametrize(
    "raw,expected_exc",
    [
        # Invalid JSON — a half-written or corrupt file. Must fail loud,
        # never be silently replaced (losing the user's real config).
        ("{not valid json", json.JSONDecodeError),
        # Valid JSON but not an object (e.g. a stray list). Claude never
        # writes this shape, so refuse rather than coerce it.
        ("[1, 2, 3]", ValueError),
    ],
)
def test_ensure_trusted_refuses_malformed_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw: str,
    expected_exc: type[Exception],
) -> None:
    """
    A malformed ``~/.claude.json`` raises and is left untouched.

    Fail-loud per project conventions: silently overwriting would
    destroy whatever the user actually had on disk.
    """
    config_path = _redirect_home(monkeypatch, tmp_path / "home")
    config_path.write_text(raw)
    workspace = tmp_path / "ws"
    workspace.mkdir()

    with pytest.raises(expected_exc):
        ensure_claude_workspace_trusted(workspace)

    # The original (malformed) bytes are preserved — no clobber occurred.
    assert config_path.read_text() == raw


def test_ensure_trusted_seeds_legacy_config_when_present(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A host with a legacy ``~/.claude/.config.json`` gets the gates seeded there.

    Claude Code loads that legacy file instead of ``~/.claude.json`` whenever
    it exists, so a seed in ``~/.claude.json`` is ignored and the trust
    dialog blocks every session rooted at the home directory.
    """
    home = tmp_path / "home"
    home_config_path = _redirect_home(monkeypatch, home)
    legacy_path = home / ".claude" / ".config.json"
    legacy_path.parent.mkdir()
    legacy_path.write_text(json.dumps({"oauthAccount": {"emailAddress": "user@example.com"}}))

    ensure_claude_workspace_trusted(home)

    data = json.loads(legacy_path.read_text())
    assert data["oauthAccount"] == {"emailAddress": "user@example.com"}
    assert data["hasCompletedOnboarding"] is True
    assert data["projects"][str(home.resolve())]["hasTrustDialogAccepted"] is True
    # Writing the file Claude ignores would leave the prompt in place.
    assert not home_config_path.exists()


@pytest.mark.parametrize(
    "config_dir,legacy_in,custom_oauth,expected",
    [
        (None, None, False, "home/.claude.json"),
        (None, "home/.claude", False, "home/.claude/.config.json"),
        ("selected", None, False, "selected/.claude.json"),
        ("selected", "selected", False, "selected/.config.json"),
        # The legacy lookup follows the selected config dir, not ~/.claude.
        ("selected", "home/.claude", False, "selected/.claude.json"),
        (None, None, True, "home/.claude-custom-oauth.json"),
        ("selected", None, True, "selected/.claude-custom-oauth.json"),
        (None, "home/.claude", True, "home/.claude/.config.json"),
        # An empty selector moves only the legacy lookup, to Claude's cwd.
        ("", "home/.claude", False, "home/.claude.json"),
        ("", "workspace", False, "workspace/.config.json"),
        ("", None, True, "home/.claude-custom-oauth.json"),
    ],
)
def test_claude_global_config_path_matches_claude_resolution(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config_dir: str | None,
    legacy_in: str | None,
    custom_oauth: bool,
    expected: str,
) -> None:
    """
    The resolved path follows Claude Code's own global-config lookup order.

    :param config_dir: ``CLAUDE_CONFIG_DIR`` as a directory under
        ``tmp_path`` (e.g. ``"selected"``), ``""`` for an explicitly empty
        value, or ``None`` to leave it unset.
    :param legacy_in: Directory under ``tmp_path`` holding a legacy
        ``.config.json``, or ``None`` for no legacy file.
    :param custom_oauth: Whether ``CLAUDE_CODE_CUSTOM_OAUTH_URL`` is set.
    :param expected: Expected path relative to ``tmp_path``.
    """
    _redirect_home(monkeypatch, tmp_path / "home")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    if config_dir:
        (tmp_path / config_dir).mkdir()
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / config_dir))
    elif config_dir == "":
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", "")
    if legacy_in is not None:
        (tmp_path / legacy_in).mkdir(parents=True, exist_ok=True)
        (tmp_path / legacy_in / ".config.json").write_text("{}")
    if custom_oauth:
        monkeypatch.setenv("CLAUDE_CODE_CUSTOM_OAUTH_URL", "https://oauth.example.test")

    assert claude_global_config_path(workspace) == tmp_path / expected


def test_claude_global_config_path_uses_launch_env_and_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Selectors come from Claude's launch env, and a relative dir from its cwd.

    The runner's own ``HOME`` and ``CLAUDE_CONFIG_DIR`` must not decide the
    file when the terminal is launched with different values.
    """
    _redirect_home(monkeypatch, tmp_path / "runner-home")
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "runner-config"))
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    launch_env = {"HOME": str(tmp_path / "home"), "CLAUDE_CONFIG_DIR": "relcfg"}

    assert (
        claude_global_config_path(workspace, launch_env) == workspace / "relcfg" / ".claude.json"
    )
    (workspace / "relcfg").mkdir()
    (workspace / "relcfg" / ".config.json").write_text("{}")
    assert (
        claude_global_config_path(workspace, launch_env) == workspace / "relcfg" / ".config.json"
    )
    home_only = {"HOME": str(tmp_path / "home")}
    assert claude_global_config_path(workspace, home_only) == tmp_path / "home" / ".claude.json"
    # Claude joins both values verbatim: a relative HOME and a literal ``~``
    # resolve against its working directory, not the runner's home or cwd.
    assert claude_global_config_path(workspace, {"HOME": "relhome"}) == (
        workspace / "relhome" / ".claude.json"
    )
    # Without a usable HOME, Claude uses the account home, not the runner's.
    account_home = tmp_path / "account-home"
    monkeypatch.setattr(claude_native_bridge, "_account_home_dir", lambda: account_home)
    assert claude_global_config_path(workspace, {}) == account_home / ".claude.json"
    assert claude_global_config_path(workspace, {"HOME": ""}) == account_home / ".claude.json"
    tilde_env = {"HOME": str(tmp_path / "home"), "CLAUDE_CONFIG_DIR": "~/cfg"}
    assert (
        claude_global_config_path(workspace, tilde_env) == workspace / "~" / "cfg" / ".claude.json"
    )


@pytest.mark.parametrize("config_source", ["home", "config", "legacy"])
def test_absolute_claude_config_paths_do_not_require_process_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    config_source: str,
) -> None:
    """Absolute config paths remain usable after the runner's cwd is removed."""
    from omnigent.onboarding.ambient import claude_user_settings_path

    home = tmp_path / "home"
    env = {"HOME": str(home)}
    config_dir = home / ".claude"
    expected_global = home / ".claude.json"
    if config_source != "home":
        config_dir = tmp_path / "config"
        env["CLAUDE_CONFIG_DIR"] = str(config_dir)
        expected_global = config_dir / ".claude.json"
    if config_source == "legacy":
        config_dir.mkdir()
        expected_global = config_dir / ".config.json"
        expected_global.write_text("{}")

    def missing_cwd() -> Path:
        raise FileNotFoundError("process cwd was removed")

    monkeypatch.setattr(Path, "cwd", missing_cwd)
    assert claude_global_config_path(env=env) == expected_global
    assert claude_user_settings_path(env=env) == config_dir / "settings.json"


def test_claude_global_config_path_removes_dot_dot_like_path_join(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``..`` segments are removed lexically, as Claude's ``path.join`` does.

    A missing intermediate directory or a symlink before ``..`` must not change
    the selected file, and the legacy lookup follows the same rule. Seeding
    writes the launch env's file and leaves the runner's ``~/.claude.json``.
    """
    runner_config = _redirect_home(monkeypatch, tmp_path / "home")
    workspace = tmp_path / "workspace"
    (workspace / "selected").mkdir(parents=True)
    elsewhere = tmp_path / "elsewhere" / "deep"
    elsewhere.mkdir(parents=True)
    (workspace / "link").symlink_to(elsewhere)
    home = {"HOME": str(tmp_path / "home")}

    for config_dir in ("x/../selected", "link/../selected", str(workspace / "x/../selected")):
        env = {**home, "CLAUDE_CONFIG_DIR": config_dir}
        assert claude_global_config_path(workspace, env) == workspace / "selected" / ".claude.json"
    # Seeding through the selector updates the existing file without creating ``x``.
    env = {**home, "CLAUDE_CONFIG_DIR": "x/../selected"}
    ensure_claude_workspace_trusted(workspace, env=env)
    data = json.loads((workspace / "selected" / ".claude.json").read_text())
    assert data["projects"][str(workspace.resolve())]["hasTrustDialogAccepted"] is True
    assert not (workspace / "x").exists()
    assert not runner_config.exists()
    (workspace / "selected" / ".config.json").write_text("{}")
    assert claude_global_config_path(workspace, env) == workspace / "selected" / ".config.json"
    assert not (workspace / "x").exists()


def test_ensure_trusted_updates_a_symlinked_config_in_place(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A symlinked legacy config stays a symlink; its target receives the seed.

    Dotfile managers often link ``~/.claude/.config.json`` into a repository,
    so the atomic replace must not swap the link for a standalone file.
    """
    home = tmp_path / "home"
    _redirect_home(monkeypatch, home)
    target = tmp_path / "dotfiles" / "claude-config.json"
    target.parent.mkdir()
    target.write_text(json.dumps({"oauthAccount": {"emailAddress": "user@example.com"}}))
    link = home / ".claude" / ".config.json"
    link.parent.mkdir()
    link.symlink_to(target)

    ensure_claude_workspace_trusted(home)

    assert link.is_symlink()
    data = json.loads(target.read_text())
    assert data["oauthAccount"] == {"emailAddress": "user@example.com"}
    assert data["projects"][str(home.resolve())]["hasTrustDialogAccepted"] is True


def test_ensure_trusted_refuses_broken_or_looping_config_symlinks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A dangling or looping config symlink is refused rather than written through.

    Writing through a dangling link would create a new config at an arbitrary
    target; a loop cannot be resolved at all.
    """
    home = tmp_path / "home"
    _redirect_home(monkeypatch, home)
    link = home / ".claude.json"
    missing_target = tmp_path / "elsewhere" / "claude.json"
    link.symlink_to(missing_target)

    with pytest.raises(ValueError, match="broken or looping symlink"):
        ensure_claude_workspace_trusted(home)
    assert not missing_target.parent.exists()

    link.unlink()
    loop = home / "loop.json"
    loop.symlink_to(link)
    link.symlink_to(loop)
    with pytest.raises(ValueError, match="broken or looping symlink"):
        ensure_claude_workspace_trusted(home)


def test_ensure_trusted_refuses_a_non_file_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A config path that exists but is not a regular file is refused, not replaced."""
    home = tmp_path / "home"
    _redirect_home(monkeypatch, home)
    (home / ".claude" / ".config.json").mkdir(parents=True)

    with pytest.raises(ValueError, match="not a regular file"):
        ensure_claude_workspace_trusted(home)

    assert (home / ".claude" / ".config.json").is_dir()


@pytest.mark.parametrize("cowork", [False, True])
def test_claude_global_config_path_normalizes_legacy_lookup_to_nfc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cowork: bool,
) -> None:
    """
    User settings and legacy lookup use NFC; the modern config keeps its spelling.

    Claude Code normalizes its config dir to NFC before checking for a legacy
    ``.config.json`` but joins ``.claude.json`` onto the raw value, which
    differ on a byte-sensitive filesystem.
    """
    import unicodedata

    from omnigent.onboarding.ambient import claude_user_settings_path

    _redirect_home(monkeypatch, tmp_path / "home")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    decomposed = str(tmp_path / unicodedata.normalize("NFD", "caf\u00e9"))
    composed = unicodedata.normalize("NFC", decomposed)
    env = {"HOME": str(tmp_path / "home"), "CLAUDE_CONFIG_DIR": decomposed}
    if cowork:
        env["CLAUDE_CODE_USE_COWORK_PLUGINS"] = "1"

    filename = "cowork_settings.json" if cowork else "settings.json"
    assert claude_user_settings_path(workspace, env) == Path(composed) / filename
    assert claude_global_config_path(workspace, env) == Path(decomposed) / ".claude.json"
    Path(composed).mkdir()
    (Path(composed) / ".config.json").write_text("{}")
    if (Path(decomposed) / ".config.json").exists():
        pytest.skip("filesystem treats NFC and NFD names as the same file")
    assert claude_global_config_path(workspace, env) == Path(composed) / ".config.json"


def test_display_cost_approval_popup_builds_detached_tmux_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Fires a detached ``display-popup`` at the advertised pane running the
    cost-popup module with all resolve inputs.

    Proves the modal targets the right tmux socket + pane + attached
    client (``-c``), launches :mod:`omnigent.native.native_cost_popup`, and
    forwards the session/elicitation/message plus THIS bridge's
    ``permission_hook.json`` (where the popup reads the Omnigent url/token). A
    failure means native approval would render at the wrong pane/client,
    run the wrong program, or omit an input the resolve POST needs — i.e.
    it silently wouldn't work.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    (bridge_dir / "tmux.json").write_text(
        json.dumps({"socket_path": "/tmp/x.sock", "tmux_target": "claude:0.0"}),
        encoding="utf-8",
    )
    # One client attached — display-popup must target it via ``-c`` since
    # the runner invoking the helper is not itself a tmux client.
    monkeypatch.setattr(native_cost_popup, "_list_tmux_clients", lambda _s, _t: ["/dev/pts/9"])

    captured: dict[str, Any] = {}

    class _FakePopen:
        """Records the argv/kwargs; deliberately has no ``wait()`` so the
        test fails loud if the helper ever blocks on the popup."""

        def __init__(self, args: list[str], **kwargs: Any) -> None:
            captured["args"] = args
            captured["kwargs"] = kwargs

    monkeypatch.setattr(subprocess, "Popen", _FakePopen)

    display_cost_approval_popup(
        bridge_dir,
        session_id="conv_abc123",
        elicitation_id="elicit_deadbeef",
        message="Cost $0.12 crossed the $0.10 checkpoint. Continue?",
        timeout_s=1.0,
    )

    args = captured["args"]
    # Targets the advertised socket + pane via display-popup -E (so the
    # popup closes when the script exits).
    assert args[:5] == ["tmux", "-S", "/tmp/x.sock", "display-popup", "-E"]
    # Must target the attached client explicitly; without -c the runner
    # (not a tmux client) gets "no current client" and nothing renders.
    assert args[args.index("-c") + 1] == "/dev/pts/9"
    # The pane comes from tmux.json; a wrong target would render nowhere.
    assert args[args.index("-t") + 1] == "claude:0.0"
    # Inner command runs the popup module with every resolve input.
    inner = shlex.split(args[-1])
    assert "omnigent.native.native_cost_popup" in inner
    assert "conv_abc123" in inner  # --session-id value
    assert "elicit_deadbeef" in inner  # --elicitation-id value
    assert "Cost $0.12 crossed the $0.10 checkpoint. Continue?" in inner  # --message
    # AP-routing config must point at THIS bridge's permission_hook.json so
    # the popup reads the matching ap_server_url + auth headers.
    cfg = inner[inner.index("--config-file") + 1]
    assert cfg.endswith("permission_hook.json")
    assert str(bridge_dir) in cfg
    # Detached, non-interactive stdio — the runner handler must not inherit
    # a tty or block; DEVNULL on all three proves fire-and-forget.
    assert captured["kwargs"]["stdin"] == subprocess.DEVNULL
    assert captured["kwargs"]["stdout"] == subprocess.DEVNULL
    assert captured["kwargs"]["stderr"] == subprocess.DEVNULL


def test_display_cost_approval_popup_honors_config_file_override(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A ``config_file`` override is forwarded instead of permission_hook.json.

    The runner passes a freshly-minted AP-routing snapshot here so a cost gate
    firing late in a session reads a live bearer, not the stale launch token in
    permission_hook.json. Without honoring the override the verdict POST would
    401 and silently lose the approval.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    (bridge_dir / "tmux.json").write_text(
        json.dumps({"socket_path": "/tmp/x.sock", "tmux_target": "claude:0.0"}),
        encoding="utf-8",
    )
    monkeypatch.setattr(native_cost_popup, "_list_tmux_clients", lambda _s, _t: ["/dev/pts/9"])
    captured: dict[str, Any] = {}
    monkeypatch.setattr(
        subprocess, "Popen", lambda args, **kwargs: captured.setdefault("args", args)
    )
    fresh = bridge_dir / "cost_popup.json"

    display_cost_approval_popup(
        bridge_dir,
        session_id="conv_abc123",
        elicitation_id="elicit_deadbeef",
        message="continue?",
        timeout_s=1.0,
        config_file=fresh,
    )

    inner = shlex.split(captured["args"][-1])
    cfg = inner[inner.index("--config-file") + 1]
    assert cfg == str(fresh)
    assert not cfg.endswith("permission_hook.json")


def test_display_cost_approval_popup_skips_when_no_client_attached(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    With the pane advertised but NO client attached, no popup is fired.

    A ``display-popup`` needs an attached client to render on; with none
    (e.g. the web Terminal tab closed) tmux would error "no current
    client". The helper must skip cleanly — NOT spawn a doomed ``tmux`` —
    leaving the web ApprovalCard as the answer surface. A regression here
    (spawning anyway) means noisy failed popups and, worse, masks that the
    real surface is the web card.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    (bridge_dir / "tmux.json").write_text(
        json.dumps({"socket_path": "/tmp/x.sock", "tmux_target": "claude:0.0"}),
        encoding="utf-8",
    )
    # No client attached.
    monkeypatch.setattr(native_cost_popup, "_list_tmux_clients", lambda _s, _t: [])

    spawned: list[list[str]] = []

    class _FakePopen:
        def __init__(self, args: list[str], **kwargs: Any) -> None:
            spawned.append(args)

    monkeypatch.setattr(subprocess, "Popen", _FakePopen)

    display_cost_approval_popup(
        bridge_dir,
        session_id="conv_abc123",
        elicitation_id="elicit_x",
        message="msg",
        timeout_s=1.0,
    )

    # No popup spawned when there is no client to render it on.
    assert spawned == []


def test_display_cost_approval_popup_raises_when_pane_not_advertised(
    tmp_path: Path,
) -> None:
    """
    With no ``tmux.json`` (pane not attached), the helper raises.

    The runner handler catches this as a best-effort miss so the web
    ApprovalCard stays the answer surface; it must NOT fire a popup at a
    nonexistent pane. A pass-through (no raise) would mean the runner
    couldn't tell the pane was absent.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    with pytest.raises(RuntimeError):
        display_cost_approval_popup(
            bridge_dir,
            session_id="conv_abc123",
            elicitation_id="elicit_x",
            message="msg",
            timeout_s=0.05,
        )


def test_claude_prompt_rendered_sees_prompt_above_default_footer() -> None:
    """
    The readiness scan reaches the prompt glyph above Claude's footer.

    Claude Code 2.1.x renders a footer below the input box (the box's
    closing rule line, the cwd/status line, the model+effort line, and
    the permission-mode hint), so the live ``❯`` row is the 5th
    non-empty line from the bottom — NOT the last. The prior 4-line scan
    window never reached it and the web-UI readiness gate timed out with
    "did not become ready" even though the box was mounted. A failure
    here means the scan window regressed below 5 and the first web
    message would be dropped.
    """
    pane = "\n".join(
        [
            "────────────────────────────────────────",  # input box top rule
            "❯ ",  # the live prompt row (5th non-empty line from bottom)
            "────────────────────────────────────────",  # box closing rule
            "  alice: /home/alice/proj   Remote Control failed",  # status line
            "  Opus 4.8 (1M context) | effort:high",  # model + effort line
            "  ⏵⏵ don't ask on (shift+tab to cycle) · ← for agents",  # hint line
        ]
    )
    # ``❯`` is 5 non-empty lines above the bottom (rule + status + model
    # + hint sit below it), so only a scan window of >= 5 reaches it.
    assert _claude_prompt_rendered(pane) is True


def test_claude_prompt_rendered_sees_prompt_above_running_turn_footer() -> None:
    """
    The readiness scan reaches the prompt above a tall running-turn footer.

    When a web-UI message is injected while Claude is mid-turn, the footer
    grows extra status rows below the input box — a running-subagent line
    (``○ Explore …``) on top of the usual box rule, model, auto-mode, and
    branch rows. That pushes the live ``❯`` row to the 6th non-empty line
    from the bottom, one past the old 5-line window, so the readiness gate
    timed out and the web UI rendered a spurious "did not become ready"
    runtime-error card even though the terminal was healthy.
    """
    pane = "\n".join(
        [
            "────────────────────────────────────────",  # input box top rule
            "❯ ",  # the live prompt row (6th non-empty line from bottom)
            "────────────────────────────────────────",  # box closing rule
            "  Opus 4.8 (1M context) | thinking medium",  # model + effort line
            "  ⏵⏵ auto mode on (shift+tab to cycle)",  # permission-mode hint
            "  main",  # branch label
            "  ○ Explore  Find session sidebar state… 1m 4s",  # subagent status
        ]
    )
    assert _claude_prompt_rendered(pane) is True


def test_claude_prompt_rendered_sees_prompt_above_subagent_fanout_footer() -> None:
    """
    The readiness scan reaches the prompt above an unbounded subagent footer.

    A subagent fan-out renders one ``○ Explore …`` row per concurrent
    subagent, so the running-turn footer height is unbounded. Here five
    subagents plus the model/auto-mode/branch rows push the live ``❯`` row
    to the 12th non-empty line from the bottom — far past any fixed scan
    window. The box rule below ``❯`` (the input box's closing frame) is
    what admits it, so the scan must reach the glyph at this depth and the
    web UI must NOT render a spurious "did not become ready" card.
    """
    pane = "\n".join(
        [
            "────────────────────────────────────────",  # input box top rule
            "❯ Press up to edit queued messages",  # the live prompt row
            "────────────────────────────────────────",  # box closing rule
            "  Opus 4.8 (1M context) | thinking medium | 398.1k/1M (39%)",
            "  ⏵⏵ auto mode on (shift+tab to cycle)",
            "  main",
            "  ○ Explore  Angle A: line-by-line diff scan   1m 35s",
            "  ○ Explore  Angle C: cross-file tracer         56s",
            "  ○ Explore  Angle D: reuse                      46s",
            "  ○ Explore  Angle F: efficiency                 31s",
            "  ○ Explore  Angle G: altitude                   21s",
        ]
    )
    assert _claude_prompt_rendered(pane) is True


def test_claude_prompt_rendered_ignores_unframed_glyph_deep_in_tail() -> None:
    """
    A glyph in the wider window without a box rule below is not trusted.

    The framed window that lets the scan reach a prompt under a tall
    running-turn footer must not resurrect the scrollback false positive:
    a ``❯`` echoed into prior output sits in the wider window too, but
    without the input box's closing ``────`` rule beneath it. Only plain
    output follows here, so the gate must still report "not ready".
    """
    pane = "\n".join(
        [
            "❯ old prompt echo",  # 6th non-empty line from bottom, no rule below
            "output line 1",
            "output line 2",
            "output line 3",
            "output line 4",
            "output line 5",
        ]
    )
    assert _claude_prompt_rendered(pane) is False


def test_claude_prompt_rendered_ignores_custom_api_key_menu() -> None:
    """The custom-API-key menu's selected row is not the chat input.

    Claude Code's startup "Detected a custom API key" confirmation renders
    its highlighted choice with the same ``❯`` glyph the chat composer uses
    (``❯ 2. No (recommended)``). Treating it as ready pastes the first web
    message into the menu, so no turn starts — the tmux delivery false
    positive this guards against.
    """
    pane = "\n".join(
        [
            "Detected a custom API key in your environment",
            "Do you want to use this API key?",
            "  1. Yes",
            "❯ 2. No (recommended)",  # selected menu row, NOT the chat input
        ]
    )
    assert _claude_prompt_rendered(pane) is False


def test_claude_prompt_rendered_sees_chat_input_below_menu_glyph() -> None:
    """A real chat prompt still reads ready even past a menu-shaped echo.

    A numbered ``❯`` choice echoed into scrollback must not suppress the
    live input box below it: the chat ``❯`` row (no numbered choice after
    the glyph) is the one that marks readiness.
    """
    pane = "\n".join(
        [
            "❯ 2. No (recommended)",  # scrollback echo of a prior menu row
            "output",
            "────────────────────────────────────────",  # input box top rule
            "❯ ",  # the live chat prompt
            "────────────────────────────────────────",  # box closing rule
            "  Opus 4.8 (1M context) | effort:high",
        ]
    )
    assert _claude_prompt_rendered(pane) is True


@pytest.mark.parametrize("needle", ["to", "a", "edit queued"])
def test_queued_message_hint_is_not_a_draft_for_submit_verification(needle: str) -> None:
    """
    A queued message leaves Claude's empty input box showing its hint, not a draft.

    The hint's words are substrings of short messages, so a one-word
    message matched the hint and its submit was reported as rejected.
    """
    rule = "─" * 40
    pane = "\n".join(
        [
            rule,
            "❯ Press up to edit queued messages",
            rule,
            "  Opus 4.8 (1M context) | effort:high",
        ]
    )
    assert claude_native_bridge._draft_in_input_box(pane, needle) is False


def test_a_draft_scrolled_past_its_first_line_is_seen_by_its_end() -> None:
    """
    A draft taller than the box keeps only its end in view, which the tail marker finds.

    The first-line marker alone missed it, so long messages were submitted blind
    and a swallowed Enter left them unsent in the box.
    """
    content = (
        "Please review the change. " + "Check each caller carefully. " * 20 + "Then run tests."
    )
    rule = "─" * 60
    pane = "\n".join(
        [rule, "❯ each caller carefully. Check each caller", "  carefully. Then run tests.", rule]
    )
    needle = claude_native_bridge._submit_needle(content)
    tail_needle = claude_native_bridge._submit_tail_needle(content)

    assert claude_native_bridge._draft_in_input_box(pane, needle) is False
    assert claude_native_bridge._draft_in_input_box(pane, needle, tail_needle=tail_needle) is True
    empty_box = "\n".join([rule, "❯ ", rule])
    assert not claude_native_bridge._draft_in_input_box(empty_box, needle, tail_needle=tail_needle)


@pytest.mark.parametrize(
    ("content", "pane"),
    [
        (
            "q3 [System: sub-agent example-3 finished (completed) — 1 result waiting in inbox. "
            "Call sys_read_inbox to collect.] Then summarise the result for the user in two "
            "short paragraphs and list any follow-up work it mentions.",
            "\n".join(
                [
                    "❯ q2 queued",
                    "  follow-up number 2.",
                    "  ctrl+x ctrl+s to send now",
                    "",
                    "✻ Imagining… (40s)",
                    "",
                    "─── ↑ 6 more " + "─" * 14,
                    "  collect.] Then",
                    "  summarise the result",
                    "  for the user in two",
                    "  short paragraphs and",
                    "  list any follow-up work",
                    "  it mentions.",
                    "─" * 27,
                    "",
                    "  ⏸ manual mode on",
                ]
            ),
        ),
        (
            "[System: sub-agent example finished (completed) — 1 result waiting in inbox. "
            "Call sys_read_inbox to collect.]",
            "\n".join(
                [
                    "✻ Worked for 34s",
                    "  9:48 PM",
                    "─── ↑ 2 more " + "─" * 14,
                    "  [System: sub-agent example",
                    "  finished (completed) — 1",
                    "  result waiting in inbox.",
                    "  Call sys_read_inbox to",
                    "  collect.]",
                    "─" * 27,
                    "  ⏵⏵ auto mode on",
                ]
            ),
        ),
        # A titled session keeps its title on the same rule as the scroll count.
        (
            "Rebase the branch onto main, rerun the failing suite, and summarise which "
            "tests still fail with a one-line cause for each.",
            "\n".join(
                [
                    "✻ Worked for 6m 51s · done 10:18 PM",
                    "─── ↑ 1 more " + "─" * 40 + " fix flaky suite ─",
                    "  rerun the failing suite, and summarise which tests",
                    "  still fail with a one-line cause for each.",
                    "─" * 70,
                    "  Opus 5.5 │ high │ 38.4k/1M │ ~/project",
                ]
            ),
        ),
    ],
    ids=["below-queued-messages", "sub-agent-wake-notice", "titled-session"],
)
def test_a_draft_overflowing_a_narrow_input_box_is_seen_by_its_end(
    content: str, pane: str
) -> None:
    """A draft wrapped past a narrow box shows only its end, under a "↑ N more" rule."""
    needle = claude_native_bridge._submit_needle(content)
    tail_needle = claude_native_bridge._submit_tail_needle(content)

    assert claude_native_bridge._draft_in_input_box(pane, needle, tail_needle=tail_needle) is True
    assert (
        claude_native_bridge._occupying_surface(pane)
        == claude_native_bridge._SCROLLED_DRAFT_SURFACE
    )


@pytest.mark.parametrize(
    ("content", "expected"),
    [
        ("first line\nlast line of the draft", "last line of the draft"),
        ("x" * 30 + " and the final words here", "and the final words here"),
        ("long first line here\nok", ""),
        ("before\tafter the tab char", "after the tab char"),
        ("   \n  ", ""),
    ],
    ids=["last-line", "truncated", "too-short", "after-control-char", "blank"],
)
def test_submit_tail_needle(content: str, expected: str) -> None:
    """The tail marker is the end of the last line, or empty when too short to be specific."""
    assert claude_native_bridge._submit_tail_needle(content) == expected


def test_typed_draft_is_still_seen_beside_the_queued_message_hint() -> None:
    """A real draft in the box is still detected when the same words appear in it."""
    rule = "─" * 40
    pane = "\n".join([rule, "❯ to fix the bug", rule, "  Opus 4.8 (1M context) | effort:high"])
    assert claude_native_bridge._draft_in_input_box(pane, "to") is True


def test_claude_prompt_rendered_sees_numbered_draft_in_framed_input() -> None:
    """A numbered composer draft is distinguished from an unframed menu row."""
    pane = "\n".join(
        [
            "────────────────────────────────────────",
            "❯ 2. buy milk",
            "────────────────────────────────────────",
            "  Opus 4.8 (1M context) | effort:high",
        ]
    )
    assert _claude_prompt_rendered(pane) is True


def test_claude_prompt_rendered_sees_prompt_under_labelled_rule() -> None:
    """
    A label on the box's opening rule does not hide the input box.

    Claude Code breaks the opening rule with the session's title
    (``"──── 01007290 ─"``). Requiring every glyph on the rule to be a
    rule glyph made ``_composer_row`` anchor on the *closing* rule
    instead, pick the footer row below it, and report "no input box" with
    ``❯`` plainly on screen. The turn then waited out
    ``_CLAUDE_PROMPT_TIMEOUT_S`` and the person's message was never
    delivered. Pane shape is taken from a session that hit this.
    """
    rule = "─" * 40
    pane = "\n".join(
        [
            "● 2 background agents launched (↓ to manage)",
            "  ⎿  Interrupted · What should Claude do instead?",
            f"{rule} 01007290 ─",  # opening rule, labelled with the session title
            "❯ ",
            rule,  # closing rule
            "  Opus 4.8 (1M) │ xhigh │ 237.7k/1M $4.64",
            "  ⏵⏵ auto mode on (shift+tab to cycle)",
            "  ◯ support-agent:enrichment-ru…  Connecting     40s · ↓ 66.3k tokens",
        ]
    )
    assert _claude_prompt_rendered(pane) is True


def test_claude_prompt_rendered_sees_prompt_under_pane_wide_label() -> None:
    """
    A label that fills the rule still does not hide the input box.

    Claude Code right-aligns the title, so the run of glyphs left of it
    shrinks as the title grows and is a single glyph once the title nears
    the pane width. The pane is only as wide as the person's browser
    terminal (``window-size latest`` plus the web client's own
    ``refresh-client -C``), so an ordinary title on a narrow terminal
    reaches that shape — and requiring a longer leading run left the
    labelled-rule turn timing out there exactly as it did before. Pane
    shape is taken from a 50-column session.
    """
    rule = "─" * 50
    pane = "\n".join(
        [
            "  ⎿  Session renamed to:",
            "     fix-the-billing-webhook-retry-backoff-path-now",
            "─ fix-the-billing-webhook-retry-backoff-path-now ─",  # 1-glyph lead
            "❯ ",
            rule,  # closing rule
            "  Opus 4.8 (1M) │ high │ 0/1M $0.00",
            "  ⏵⏵ auto mode on (shift+tab to cycle)",
        ]
    )
    assert _claude_prompt_rendered(pane) is True


@pytest.mark.parametrize(
    "line",
    [
        "─" * 40,  # plain rule
        "───",  # shortest plain rule
        "╭" + "─" * 10 + "╮",  # cornered rule
        "─" * 40 + " 01007290 ─",  # labelled with a session title
        "─" * 40 + " design doc work ─",  # label carrying spaces
        # Claude Code right-aligns the label, so the leading run shrinks to a
        # single glyph once the title nears the pane width. Both of these come
        # off a real pane: a 75-char title at 80 columns, and an ordinary
        # 46-char title on a browser terminal only 50 columns wide.
        "── " + "t" * 75 + " ─",
        "─ fix-the-billing-webhook-retry-backoff-path-now ─",
        # A title too long for the row leaves no leading run: Claude Code
        # truncates it and draws the padded label from the first column, then
        # one or two glyphs. The first comes off a 42-column pane after /rename.
        " Investigate the flaky billing webhook … ─",
        " " + "t" * 38 + " ──",
    ],
)
def test_is_box_rule_accepts_rules(line: str) -> None:
    """Plain, cornered and labelled rules all frame the input box."""
    assert _is_box_rule(line) is True


@pytest.mark.parametrize(
    "line",
    [
        "❯ 2. No (recommended)",  # a menu row, not a rule
        "│ cell │",  # vertical glyphs bound a table cell, not a rule
        "  Opus 4.8 (1M) │ xhigh │ 237.7k/1M $4.64",  # footer row
        "output line 1",
        "─ x ─",  # narrower than _MIN_TITLED_RULE_WIDTH
        # Wide enough to clear the width floor, so only the vertical frame
        # glyphs keep these off the rule list.
        "│ a longer table cell │",
        "│ a very wide pasted table cell indeed │",
        "──",  # shorter than the minimum rule
        "│   │",  # nested pipes + spaces: pasted table indentation, not a rule
        "│   │   │",  # deeper nesting, same shape
        "│   ├── src",  # a ``tree`` row
        "─" * 40 + " a │ b ─",  # a rule glyph inside the label
        # Only a label padded from the first column may stand in for the run.
        "  " + "t" * 38 + "… ─",  # indented like a transcript or draft row
        "t" * 39 + "… ─",  # no padding space before the text
        " " + "t" * 37 + " ───",  # more glyphs than Claude Code pads a label with
        " a │ b row filling label … ─",  # a vertical glyph inside the label
        "─── ↑ 6 more " + "─" * 20 + " a │ b ─",  # a frame glyph inside a scrolled title
    ],
)
def test_is_box_rule_rejects_non_rules(line: str) -> None:
    """Ordinary rows must not pass as a rule now that labels are allowed."""
    assert _is_box_rule(line) is False


@pytest.mark.parametrize(
    ("line", "start"),
    [
        ("─" * 40, 0),
        ("  " + "─" * 40, 2),  # a rule typed into a draft, under the glyph
        ("─" * 30 + " my session ─", 0),
        (" Investigate the flaky billing webhook … ─", 0),  # padding, not indent
        ("─── ↑ 6 more " + "─" * 20 + " my session ─", 0),  # scroll count beside a title
    ],
)
def test_box_rule_start_reports_the_rule_column(line: str, start: int) -> None:
    """A row-filling label's padding space belongs to the rule, so it starts at column 0."""
    assert claude_native_bridge._box_rule_start(line) == start


def test_claude_prompt_rendered_sees_prompt_under_row_filling_title() -> None:
    """
    A title too long for the row does not hide the input box.

    Claude Code then drops the glyph run left of the title, truncates the
    title with ``…`` and starts the rule with the label's padding space.
    Reading that row as text left no opening rule, so every message waited
    out the readiness budget and the timeout reaped the live pane. Pane
    shape is taken from Claude Code 2.1.312 at 42 columns after ``/rename``.
    """
    pane = "\n".join(
        [
            "  ⎿ Session renamed to: Investigate the",
            "    flaky billing webhook retry backoff in",
            "    the staging cluster",
            "                      ◐ medium · /effort",
            " Investigate the flaky billing webhook … ─",  # opening rule
            "❯ ",
            "─" * 42,  # closing rule
            "  Opus 5.5 │ medium │ 0/1M $0.00",
            "  ⏵⏵ auto mode on (shift+tab to cycle)",
        ]
    )
    assert _claude_prompt_rendered(pane) is True


def test_composer_box_reads_draft_under_row_filling_title() -> None:
    """The rows between a row-filling title and the closing rule are the whole box."""
    pane = "\n".join(
        [
            " Investigate the flaky billing webhook … ─",
            "❯ fix the bug",
            "  in foo.py",
            "─" * 42,
            "  ⏵⏵ auto mode on (shift+tab to cycle)",
        ]
    )
    assert claude_native_bridge._composer_box(pane) == claude_native_bridge._ComposerBox(
        ["❯ fix the bug", "  in foo.py"], framed=True
    )


def test_claude_prompt_rendered_sees_prompt_over_pasted_tree_output() -> None:
    """
    Box glyphs inside a multi-line draft do not hide the input box.

    Admitting any run of rule glyphs and spaces as a rule would make a
    pasted ``tree``/table line (``"│   │"``) an *interior* rule.
    ``_composer_row`` takes the row under the last two rules, so that
    false rule and the closing rule would be the pair it checks — skipping
    the real opening rule where ``❯`` lives and reporting "no input box"
    for the very reason this labelled-rule fix exists.
    """
    rule = "─" * 40
    pane = "\n".join(
        [
            f"{rule} 01007290 ─",  # opening rule, labelled
            "❯ here is the layout I meant:",
            "  src",
            "  │   ├── app.py",
            "  │   │",  # pasted tree indentation — content, not a rule
            "  │   └── util.py",
            rule,  # closing rule
            "  Opus 4.8 (1M) │ xhigh │ 237.7k/1M $4.64",
        ]
    )
    assert _claude_prompt_rendered(pane) is True


def _write_deltas_lines(bridge_dir: Path, lines: list[str]) -> None:
    """
    Append raw JSONL lines to the bridge deltas file.

    :param bridge_dir: Bridge directory.
    :param lines: Already-serialized JSON strings (no trailing newline);
        each is written as its own newline-terminated record.
    :returns: None.
    """
    bridge_dir.mkdir(parents=True, exist_ok=True)
    with (bridge_dir / "message_deltas.jsonl").open("a", encoding="utf-8") as handle:
        for line in lines:
            handle.write(line + "\n")


def test_read_message_deltas_parses_and_advances_offset(tmp_path: Path) -> None:
    """
    Complete delta records parse in order and the offset reaches EOF.

    Fails if the reader drops fields or stops short of the last complete
    record — either would lose streamed chunks the forwarder must POST.
    """
    bridge_dir = tmp_path / "bridge"
    _write_deltas_lines(
        bridge_dir,
        [
            json.dumps({"message_id": "m1", "index": 0, "final": False, "delta": "Hello "}),
            json.dumps({"message_id": "m1", "index": 1, "final": True, "delta": "world"}),
        ],
    )
    result = read_message_deltas_from_offset(bridge_dir, 0)
    assert [(d.message_id, d.index, d.final, d.delta) for d in result.deltas] == [
        ("m1", 0, False, "Hello "),
        ("m1", 1, True, "world"),
    ]
    # Offset reached EOF, so a follow-up read sees nothing new.
    assert result.byte_offset == os.path.getsize(bridge_dir / "message_deltas.jsonl")
    assert read_message_deltas_from_offset(bridge_dir, result.byte_offset).deltas == []


def test_read_message_deltas_resumes_from_offset(tmp_path: Path) -> None:
    """
    A second read from the prior offset returns only newly appended records.

    Fails if the byte cursor is ignored (re-reading old chunks → the
    forwarder re-POSTs and the UI double-renders) or over-advances
    (skipping a new chunk → a gap in the live text).
    """
    bridge_dir = tmp_path / "bridge"
    _write_deltas_lines(
        bridge_dir, [json.dumps({"message_id": "m1", "index": 0, "final": True, "delta": "one"})]
    )
    first = read_message_deltas_from_offset(bridge_dir, 0)
    _write_deltas_lines(
        bridge_dir, [json.dumps({"message_id": "m2", "index": 0, "final": True, "delta": "two"})]
    )
    second = read_message_deltas_from_offset(bridge_dir, first.byte_offset)
    assert [(d.message_id, d.delta) for d in second.deltas] == [("m2", "two")]


def test_read_message_deltas_skips_partial_trailing_line(tmp_path: Path) -> None:
    """
    A half-written final line is not consumed until its newline lands.

    The hook writes each line with O_APPEND, but the reader can observe a
    record mid-write; it must leave the offset before the partial line so
    the next poll retries it. Fails if a torn line is parsed (data loss)
    or advances the offset past unterminated bytes (permanent loss).
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    complete = json.dumps({"message_id": "m1", "index": 0, "final": False, "delta": "done"}) + "\n"
    partial = json.dumps({"message_id": "m1", "index": 1, "final": True, "delta": "half"})  # no \n
    (bridge_dir / "message_deltas.jsonl").write_text(complete + partial, encoding="utf-8")

    result = read_message_deltas_from_offset(bridge_dir, 0)
    # Only the newline-terminated record is returned...
    assert [d.delta for d in result.deltas] == ["done"]
    # ...and the offset sits at the start of the partial line, so once
    # the hook finishes that line a re-read picks it up.
    assert result.byte_offset == len(complete.encode("utf-8"))


def test_read_message_deltas_skips_malformed_records(tmp_path: Path) -> None:
    """
    Lines that aren't well-formed deltas are dropped, not fatal.

    A line missing ``message_id``, with a non-string ``delta``, with a
    boolean ``index`` (``bool`` is an ``int`` subclass), or that isn't
    JSON must be skipped while still advancing past it — one bad line
    must never wedge the live tail. Fails if a malformed record is
    surfaced (→ a malformed SSE event) or halts the read.
    """
    bridge_dir = tmp_path / "bridge"
    _write_deltas_lines(
        bridge_dir,
        [
            "{not json",
            json.dumps({"index": 0, "delta": "no id"}),
            json.dumps({"message_id": "m1", "index": 0, "delta": 123}),
            json.dumps({"message_id": "m1", "index": True, "delta": "bool index"}),
            json.dumps({"message_id": "m1", "index": 2, "final": True, "delta": "good"}),
        ],
    )
    result = read_message_deltas_from_offset(bridge_dir, 0)
    # Only the one well-formed record survives; the four bad lines are
    # skipped but the offset still reached EOF (they were consumed).
    assert [(d.message_id, d.index, d.delta) for d in result.deltas] == [("m1", 2, "good")]
    assert result.byte_offset == os.path.getsize(bridge_dir / "message_deltas.jsonl")


def test_read_message_deltas_missing_file_is_empty(tmp_path: Path) -> None:
    """
    A read before the hook has written anything returns no deltas.

    Fails if a missing file raises instead of being treated as "no
    chunks yet" — the forwarder polls this every tick before streaming
    has started.
    """
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    result = read_message_deltas_from_offset(bridge_dir, 0)
    assert result.deltas == []
    assert result.byte_offset == 0


# ── compute_transcript_cumulative_cost ────────────────────────────────


def _write_transcript_jsonl(path: Path, entries: list[dict[str, Any]]) -> None:
    """
    Write transcript records as newline-terminated JSONL.

    :param path: Destination JSONL path.
    :param entries: Decoded transcript records to serialize, one per
        line, e.g. an assistant message with a ``usage`` block.
    :returns: None.
    """
    path.write_text(
        "".join(json.dumps(entry) + "\n" for entry in entries),
        encoding="utf-8",
    )


def _assistant_entry(
    *,
    model: str,
    input_tokens: int,
    output_tokens: int,
    is_sidechain: bool = False,
    request_id: str | None = None,
    message_id: str | None = None,
) -> dict[str, Any]:
    """
    Build one assistant transcript record with a usage block.

    :param model: ``message.model`` to stamp, e.g. ``"test-model"``.
    :param input_tokens: Non-cached input tokens for the usage block.
    :param output_tokens: Output tokens for the usage block.
    :param is_sidechain: When ``True`` mark the record ``isSidechain``
        (how a sub-agent message is inlined into a parent transcript).
    :param request_id: Top-level ``requestId`` to stamp, e.g.
        ``"req_A"``. ``None`` omits it.
    :param message_id: ``message.id`` to stamp, e.g. ``"msg_A"``.
        ``None`` omits it.
    :returns: A decoded transcript record dict.
    """
    entry: dict[str, Any] = {
        "message": {
            "role": "assistant",
            "model": model,
            "usage": {"input_tokens": input_tokens, "output_tokens": output_tokens},
        }
    }
    if is_sidechain:
        entry["isSidechain"] = True
    if request_id is not None:
        entry["requestId"] = request_id
    if message_id is not None:
        entry["message"]["id"] = message_id
    return entry


@pytest.mark.parametrize(
    "identities",
    [
        pytest.param([("msg_A", None), ("msg_A", None)], id="message"),
        pytest.param([(None, "req_A"), (None, "req_A")], id="request"),
        pytest.param([("msg_A", "req_A"), ("msg_A", "req_A")], id="both"),
        pytest.param([("msg_A", None), ("msg_A", "req_A")], id="request-late"),
        pytest.param([("msg_A", "req_A"), ("msg_A", None)], id="request-missing"),
        pytest.param([(None, "req_A"), ("msg_A", "req_A")], id="message-late"),
        pytest.param([("msg_A", "req_A"), (None, "req_A")], id="message-missing"),
    ],
)
def test_compute_transcript_cumulative_cost_dedupes_inference_records(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    identities: list[tuple[str | None, str | None]],
) -> None:
    """Repeated inference records retain the last priceable usage, including legacy IDs."""
    from omnigent.llms.context_window import ModelPricing

    pricing = ModelPricing(input_per_token=10.0, output_per_token=20.0)
    monkeypatch.setattr(
        "omnigent.llms.context_window.fetch_model_pricing",
        lambda model: pricing if model == "m" else None,
    )
    monkeypatch.setattr("omnigent.onboarding.provider_config.load_config", dict)
    claude_native_bridge._TRANSCRIPT_PRICING_CACHE.clear()
    path = tmp_path / "transcript.jsonl"
    (first_message_id, first_request_id), (last_message_id, last_request_id) = identities
    _write_transcript_jsonl(
        path,
        [
            _assistant_entry(
                model="m",
                input_tokens=2,
                output_tokens=1,
                message_id=first_message_id,
                request_id=first_request_id,
            ),
            _assistant_entry(
                model="m", input_tokens=1, output_tokens=1, message_id="msg_B", request_id="req_B"
            ),
            _assistant_entry(
                model="m",
                input_tokens=2,
                output_tokens=3,
                message_id=last_message_id,
                request_id=last_request_id,
            ),
            _assistant_entry(
                model="unpriced",
                input_tokens=99,
                output_tokens=99,
                message_id="msg_A",
                request_id="req_A",
            ),
        ],
    )
    cost = claude_native_bridge.compute_transcript_cumulative_cost(path, include_sidechains=True)
    assert cost == pytest.approx(110.0)


def test_tally_transcript_cost_resumes_to_the_full_read_total(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Pricing a transcript in two reads, split anywhere, matches one full read; a model
    that becomes priceable, a shorter file or a provider change re-prices from the start."""
    from omnigent.llms.context_window import ModelPricing

    pricing = ModelPricing(input_per_token=10.0, output_per_token=20.0)
    priced_models = {"m"}
    monkeypatch.setattr(
        "omnigent.llms.context_window.fetch_model_pricing",
        lambda model: pricing if model in priced_models else None,
    )
    monkeypatch.setattr("omnigent.onboarding.provider_config.load_config", dict)
    claude_native_bridge._TRANSCRIPT_PRICING_CACHE.clear()
    entries = [
        _assistant_entry(model="m", input_tokens=2, output_tokens=1, request_id="req_A"),
        _assistant_entry(model="m", input_tokens=1, output_tokens=1),
        _assistant_entry(model="later", input_tokens=1, output_tokens=0),
        _assistant_entry(
            model="m", input_tokens=2, output_tokens=3, message_id="msg_A", request_id="req_A"
        ),
        _assistant_entry(model="m", input_tokens=1, output_tokens=2),
    ]
    content = "".join(json.dumps(entry) + "\n" for entry in entries).encode("utf-8")
    path = tmp_path / "transcript.jsonl"
    for split in range(1, len(content)):
        path.write_bytes(content[:split])
        tally = claude_native_bridge.tally_transcript_cost(path, include_sidechains=True)
        path.write_bytes(content)
        tally = claude_native_bridge.tally_transcript_cost(
            path, include_sidechains=True, tally=tally
        )
        assert tally.cost_usd == pytest.approx(160.0), f"split at byte {split}"

    priced_models.add("later")
    tally = claude_native_bridge.tally_transcript_cost(path, include_sidechains=True, tally=tally)
    assert tally.cost_usd == pytest.approx(170.0)

    _write_transcript_jsonl(path, entries[:2])
    tally = claude_native_bridge.tally_transcript_cost(path, include_sidechains=True, tally=tally)
    assert tally.cost_usd == pytest.approx(70.0)

    pricing = ModelPricing(input_per_token=20.0, output_per_token=40.0)
    monkeypatch.setattr("omnigent.onboarding.provider_config.load_config", lambda: {"revision": 2})
    tally = claude_native_bridge.tally_transcript_cost(path, include_sidechains=True, tally=tally)
    assert tally.cost_usd == pytest.approx(140.0)


@pytest.mark.parametrize(
    "identities",
    [
        pytest.param([(None, None), (None, None)], id="anonymous"),
        pytest.param([("", ""), ("", "")], id="empty-ids"),
        pytest.param([(None, "req_A"), (None, "req_B")], id="distinct-requests"),
        pytest.param([("same", None), (None, "same")], id="separate-namespaces"),
        pytest.param([(None, None), (None, "__no_request_id_0")], id="anonymous-label-collision"),
    ],
)
def test_compute_transcript_cumulative_cost_sums_priced_messages(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    identities: list[tuple[str | None, str | None]],
) -> None:
    """
    Cost is the sum over every priced assistant message in the transcript.

    Asserts the exact USD total (real :func:`compute_llm_cost` math), so
    a regression in per-message summation or token pricing fails loudly —
    not just "some positive number".
    """
    from omnigent.llms.context_window import ModelPricing

    pricing = ModelPricing(input_per_token=10.0, output_per_token=20.0)
    monkeypatch.setattr("omnigent.llms.context_window.fetch_model_pricing", lambda model: pricing)
    monkeypatch.setattr("omnigent.onboarding.provider_config.load_config", dict)
    claude_native_bridge._TRANSCRIPT_PRICING_CACHE.clear()
    path = tmp_path / "transcript.jsonl"
    (first_message_id, first_request_id), (last_message_id, last_request_id) = identities
    _write_transcript_jsonl(
        path,
        [
            _assistant_entry(
                model="m",
                input_tokens=2,
                output_tokens=3,
                message_id=first_message_id,
                request_id=first_request_id,
            ),
            {"message": {"role": "user", "content": "hi"}},  # no usage → skipped
            _assistant_entry(
                model="m",
                input_tokens=1,
                output_tokens=1,
                message_id=last_message_id,
                request_id=last_request_id,
            ),
        ],
    )
    cost = claude_native_bridge.compute_transcript_cumulative_cost(path, include_sidechains=True)
    assert cost == pytest.approx(110.0)


def test_compute_transcript_cumulative_cost_refreshes_changed_custom_pricing(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Saved bindings override defaults and participate in pricing invalidation."""

    def provider_config(input_per_million: float) -> dict[str, Any]:
        return {
            "providers": {
                "anthropic-local": {
                    "kind": "local",
                    "default": True,
                    "anthropic": {
                        "base_url": "http://anthropic.local/v1",
                        "api_key": "test",
                        "pricing": {
                            "input_per_million": input_per_million,
                            "output_per_million": 0.0,
                        },
                    },
                }
            }
        }

    monkeypatch.delenv("OMNIGENT_INFERENCE_CONFIG", raising=False)
    active_config = provider_config(1.0)
    monkeypatch.setattr(
        "omnigent.onboarding.provider_config._load_config",
        lambda: active_config,
    )
    claude_native_bridge._TRANSCRIPT_PRICING_CACHE.clear()
    path = tmp_path / "transcript.jsonl"
    _write_transcript_jsonl(
        path,
        [_assistant_entry(model="self-hosted", input_tokens=1_000_000, output_tokens=0)],
    )

    assert claude_native_bridge.compute_transcript_cumulative_cost(
        path, include_sidechains=True
    ) == pytest.approx(1.0)

    active_config = provider_config(2.0)
    assert claude_native_bridge.compute_transcript_cumulative_cost(
        path, include_sidechains=True
    ) == pytest.approx(2.0)

    saved_config = provider_config(0.25)
    saved_provider = provider_config(7.0)["providers"]["anthropic-local"]
    saved_provider.pop("default")
    saved_config["providers"]["launch-named"] = saved_provider
    saved_config["inference"] = {
        "harnesses": {"claude-native": {"provider": "launch-named", "model_allowlist": []}}
    }
    saved_path = tmp_path / "inference.json"
    saved_path.write_text(json.dumps(saved_config), encoding="utf-8")
    monkeypatch.setenv("OMNIGENT_INFERENCE_CONFIG", str(saved_path))
    assert claude_native_bridge.compute_transcript_cumulative_cost(
        path, include_sidechains=True
    ) == pytest.approx(7.0)

    active_config = provider_config(100.0)
    assert claude_native_bridge.compute_transcript_cumulative_cost(
        path, include_sidechains=True
    ) == pytest.approx(7.0)

    saved_provider["anthropic"]["pricing"]["input_per_million"] = 11.0
    saved_path.write_text(json.dumps(saved_config), encoding="utf-8")
    assert claude_native_bridge.compute_transcript_cumulative_cost(
        path, include_sidechains=True
    ) == pytest.approx(11.0)


def test_compute_transcript_cumulative_cost_excludes_parent_sidechains(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    ``include_sidechains=False`` skips inlined sub-agent records.

    The parent transcript inlines a sub-agent's messages as
    ``isSidechain: true``; counting them there AND via the sub-agent's
    own transcript would double-bill, so the parent path must drop them.
    The sub-agent path (``include_sidechains=True``) counts everything.
    """
    from omnigent.llms.context_window import ModelPricing

    pricing = ModelPricing(input_per_token=10.0, output_per_token=0.0)
    monkeypatch.setattr("omnigent.llms.context_window.fetch_model_pricing", lambda model: pricing)
    claude_native_bridge._TRANSCRIPT_PRICING_CACHE.clear()
    path = tmp_path / "parent.jsonl"
    _write_transcript_jsonl(
        path,
        [
            _assistant_entry(model="m", input_tokens=5, output_tokens=0),  # own → 50
            _assistant_entry(  # inlined sub-agent → 1000
                model="m", input_tokens=100, output_tokens=0, is_sidechain=True
            ),
        ],
    )
    assert claude_native_bridge.compute_transcript_cumulative_cost(
        path, include_sidechains=False
    ) == pytest.approx(50.0)
    assert claude_native_bridge.compute_transcript_cumulative_cost(
        path, include_sidechains=True
    ) == pytest.approx(1050.0)


def test_compute_transcript_cumulative_cost_none_when_nothing_priceable(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """
    Returns ``None`` (not ``0.0``) when no message can be priced.

    Covers a missing file, a transcript with no assistant usage, and a
    model with no available pricing — each must yield ``None`` so the
    forwarder treats it as "no estimate" rather than "$0 spent".
    """
    from omnigent.llms.context_window import ModelPricing

    claude_native_bridge._TRANSCRIPT_PRICING_CACHE.clear()
    # Missing file.
    assert (
        claude_native_bridge.compute_transcript_cumulative_cost(
            tmp_path / "missing.jsonl", include_sidechains=True
        )
        is None
    )
    # File with no assistant usage.
    pricing = ModelPricing(input_per_token=10.0, output_per_token=20.0)
    monkeypatch.setattr("omnigent.llms.context_window.fetch_model_pricing", lambda model: pricing)
    no_usage = tmp_path / "no_usage.jsonl"
    _write_transcript_jsonl(no_usage, [{"message": {"role": "user", "content": "hi"}}])
    assert (
        claude_native_bridge.compute_transcript_cumulative_cost(no_usage, include_sidechains=True)
        is None
    )
    # Pricing unavailable for the model.
    claude_native_bridge._TRANSCRIPT_PRICING_CACHE.clear()
    monkeypatch.setattr("omnigent.llms.context_window.fetch_model_pricing", lambda model: None)
    priced = tmp_path / "priced.jsonl"
    _write_transcript_jsonl(priced, [_assistant_entry(model="m", input_tokens=5, output_tokens=5)])
    assert (
        claude_native_bridge.compute_transcript_cumulative_cost(priced, include_sidechains=True)
        is None
    )


def test_format_terminal_failure_tail_returns_empty_for_blank_pane() -> None:
    """
    A pane with no visible text yields no tail block.

    :returns: None.
    """
    assert claude_native_bridge._format_terminal_failure_tail("   \n\n  ") == ""


def test_format_terminal_failure_tail_includes_recent_error_lines() -> None:
    """
    The tail block carries the pane's trailing non-blank lines, so a
    startup crash surfaces in the readiness-timeout error.

    :returns: None.
    """
    pane = "ERROR  JSON Parse error: Unrecognized token '<'\n  at <parse> (:0)\n"
    tail = claude_native_bridge._format_terminal_failure_tail(pane)
    assert tail.startswith(" Last terminal output:\n")
    assert "JSON Parse error: Unrecognized token '<'" in tail


def test_format_terminal_failure_tail_caps_length(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A very long pane is truncated to the configured character cap.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TERMINAL_FAILURE_TAIL_CHARS", 50)
    pane = "\n".join(f"line {i}" for i in range(100))
    tail = claude_native_bridge._format_terminal_failure_tail(pane)
    body = tail.split("\n", 1)[1]
    assert body.startswith("…")
    # Leading ellipsis marker plus at most the configured character cap.
    assert len(body) <= 51


def test_wait_for_claude_prompt_ready_surfaces_terminal_output_on_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    On a readiness timeout, the RuntimeError carries Claude Code's own
    terminal output (e.g. a startup ``JSON Parse error``) so the cause
    surfaces in the web UI error banner, not only in the terminal.

    Without the tail, the user sees a generic "terminal did not become
    ready" timeout in the UI while the actual crash sits unread in the
    terminal pane.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    crash_pane = (
        "ERROR  JSON Parse error: Unrecognized token '<'\n"
        "  at <parse> (:0)\n"
        "  at parse (unknown)\n"
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._capture_pane",
        lambda socket_path, tmux_target: crash_pane,
    )
    # The pane is alive, so the wait runs out its budget rather than seeing it gone.
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._claude_pane_state",
        lambda socket_path, tmux_target: claude_native_bridge._ClaudePaneState(True),
    )
    with pytest.raises(RuntimeError) as excinfo:
        claude_native_bridge._wait_for_claude_prompt_ready(
            "/tmp/example/tmux.sock",
            "claude:0.0",
            timeout_s=0.0,
            extend_for_slow_boot=False,
        )
    message = str(excinfo.value)
    assert "did not become ready" in message
    assert "Last terminal output:" in message
    assert "JSON Parse error: Unrecognized token '<'" in message


def test_wait_for_claude_prompt_ready_reports_empty_capture_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A timeout where every capture came back empty says so in the error.

    An empty ``capture-pane`` (a torn read under a busy mid-turn repaint,
    not a boot crash) leaves no tail to attach. Without the poll/empty
    counts the error is indistinguishable from "Claude never rendered a
    prompt", which is what sent triage down the wrong path. The counts make
    the two failure modes tell themselves apart.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._capture_pane",
        lambda socket_path, tmux_target: "",
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._claude_pane_state",
        lambda socket_path, tmux_target: claude_native_bridge._ClaudePaneState(True),
    )
    with pytest.raises(RuntimeError) as excinfo:
        claude_native_bridge._wait_for_claude_prompt_ready(
            "/tmp/example/tmux.sock",
            "claude:0.0",
            timeout_s=0.0,
            extend_for_slow_boot=False,
        )
    message = str(excinfo.value)
    assert "did not become ready" in message
    # One poll happened (do-while), and it was empty.
    assert "1 polls, 1 empty captures" in message
    # No pane text to surface when every capture was empty.
    assert "Last terminal output:" not in message


def test_wait_for_claude_prompt_ready_tail_is_observed_not_recaptured(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The attached tail is a capture the loop saw, not a post-timeout one.

    The bug this guards: attaching a fresh capture taken *after* the
    deadline can show a healthier frame (e.g. the input box repainting as
    the turn settles) than any decision the loop actually made, so the
    error misrepresents why the gate failed. The tail must come from a
    capture observed while the loop was still deciding. A box-less capture
    followed by a box-present one that arrives only after the deadline
    proves the point: the box-present frame must NOT leak into the error.
    A live-pane stub and disabled slow-boot extension keep this zero-budget
    check focused on the error tail instead of startup recovery.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    observed = "  ✱ Working…\n  ⏵⏵ auto mode on (shift+tab to cycle)\n"
    # A frame that would satisfy the readiness check, but only ever returned
    # after the deadline has passed — mimicking the box repainting late.
    late_ready = "────────────────\n❯ \n────────────────\n  Opus 4.8\n"
    calls = {"n": 0}

    def fake_capture(socket_path: str, tmux_target: str) -> str:
        calls["n"] += 1
        # First (and only, at timeout_s=0) in-loop capture: no box.
        # Any later capture would be the box-present frame — which the
        # rewritten gate must never fetch, since it does not re-capture.
        return observed if calls["n"] == 1 else late_ready

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._capture_pane", fake_capture)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._claude_pane_state",
        lambda socket_path, tmux_target: claude_native_bridge._ClaudePaneState(True),
    )
    with pytest.raises(claude_native_bridge.ClaudePromptTimeout) as excinfo:
        claude_native_bridge._wait_for_claude_prompt_ready(
            "/tmp/example/tmux.sock",
            "claude:0.0",
            timeout_s=0.0,
            extend_for_slow_boot=False,
        )
    message = str(excinfo.value)
    # The tail reflects what the loop observed, and the late box-present
    # frame never appears — proving no post-deadline re-capture happened.
    assert "auto mode on" in message
    assert "❯" not in message
    assert calls["n"] == 1


_BOOTING_PANE = "Claude Code — connecting to host...\nThis is taking longer than usual.\n"
_READY_PANE = "────────────────\n❯ \n────────────────\n  Opus 4.8\n"


def test_wait_for_claude_prompt_ready_outlasts_base_budget_while_pane_alive(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A slow boot with a live pane is waited out past the base budget.

    The dropped-first-prompt bug: on a host where booting Claude Code
    takes longer than the base readiness budget, the gate used to give
    up even though the terminal process was alive and the composer would
    have mounted moments later — the session's very first message was
    silently lost. While ``#{pane_dead}`` affirms the process is running,
    the gate must keep polling and return once the prompt renders.
    """
    frames = iter([_BOOTING_PANE, _BOOTING_PANE, _READY_PANE])
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._capture_pane",
        lambda socket_path, tmux_target: next(frames, _READY_PANE),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._claude_pane_state",
        lambda socket_path, tmux_target: claude_native_bridge._ClaudePaneState(True),
    )
    # timeout_s=0.0 exhausts the base budget on the first poll, so any
    # successful return proves the liveness extension carried the wait.
    claude_native_bridge._wait_for_claude_prompt_ready(
        "/tmp/example/tmux.sock",
        "claude:0.0",
        timeout_s=0.0,
    )


_SIGN_IN_PANE = (
    "dbexec: launcher 1.2.3\n"
    "Logging in via SSO...\n"
    "If the browser does not open automatically, please open the following URL:\n"
    "\thttps://signin.example.com/oauth2/v1/authorize?client_id=abc&state=xyz\n"
)


def test_wait_for_claude_prompt_ready_fails_fast_with_the_sign_in_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A launcher sign-in prompt holding the pane fails delivery within a poll
    interval, carrying the address as the next step, instead of waiting out
    the budget and reaping the pane the person needs to finish signing in.
    """
    captures: list[bool] = []

    def _capture(socket_path: str, tmux_target: str, *, join_wrapped: bool = False) -> str:
        captures.append(join_wrapped)
        return _SIGN_IN_PANE

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._capture_pane", _capture)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._claude_pane_state",
        lambda socket_path, tmux_target: claude_native_bridge._ClaudePaneState(True),
    )
    with pytest.raises(claude_native_bridge.ClaudeSignInPending) as raised:
        claude_native_bridge._wait_for_claude_prompt_ready(
            "/tmp/example/tmux.sock",
            "claude:0.0",
            timeout_s=30.0,
        )
    assert raised.value.code == "databricks_sign_in_pending"
    assert raised.value.title == "Claude Code can't start until you sign in to Databricks"
    # The one-time address stays out of the error text; the card fetches the
    # live link from the host when clicked.
    assert "http" not in raised.value.remediation
    assert raised.value.remediation.startswith(
        "Open the sign-in link and sign in. Claude Code continues on its own"
    )
    # Two plain polls saw the address; each looked again with wrapped rows joined.
    assert captures == [False, True, False, True]
    assert not isinstance(raised.value, claude_native_bridge.ClaudePromptTimeout)


def test_wait_for_claude_prompt_ready_reports_a_sign_in_running_elsewhere(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A launcher waiting on another session's sign-in fails delivery as a pending
    sign-in instead of waiting out the budget and reaping the waiting pane.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._capture_pane",
        lambda socket_path, tmux_target, *, join_wrapped=False: (
            "Waiting for another process to finish OAuth on port 8020...\n^[^[\n"
        ),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._claude_pane_state",
        lambda socket_path, tmux_target: claude_native_bridge._ClaudePaneState(True),
    )
    with pytest.raises(claude_native_bridge.ClaudeSignInPending) as raised:
        claude_native_bridge._wait_for_claude_prompt_ready(
            "/tmp/example/tmux.sock",
            "claude:0.0",
            timeout_s=30.0,
        )
    assert raised.value.code == "databricks_sign_in_pending"
    assert raised.value.remediation.startswith("Finish the sign-in that another session opened")
    assert not isinstance(raised.value, claude_native_bridge.ClaudePromptTimeout)


@pytest.mark.parametrize(
    ("prompt", "description", "awaits_answer"),
    [
        ("Enter password to configure settings.\nPassword:", "a password", False),
        (
            "No Claude Code installation found. Would you like to install it? [Y/n]:",
            "installation confirmation",
            True,
        ),
    ],
    ids=["password", "install-confirmation"],
)
def test_wait_for_claude_prompt_ready_reports_a_launcher_input_prompt(
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
    description: str,
    awaits_answer: bool,
) -> None:
    """
    A launcher waiting for an answer reports its prompt without reaping the pane.

    The install question is answered in the terminal, so its refusal awaits an
    answer and the delivery holds the message for it.
    """
    monkeypatch.setattr(claude_native_bridge, "time", _VirtualClock())
    captures: list[int] = []

    def _capture(socket_path: str, tmux_target: str, *, join_wrapped: bool = False) -> str:
        captures.append(1)
        return f"Installing launcher...\n{prompt}\n"

    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._capture_pane", _capture)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._claude_pane_state",
        lambda socket_path, tmux_target: claude_native_bridge._ClaudePaneState(True),
    )
    with pytest.raises(claude_native_bridge.ClaudeTerminalDialog) as raised:
        claude_native_bridge._wait_for_claude_prompt_ready(
            "/tmp/example/tmux.sock",
            "claude:0.0",
            timeout_s=30.0,
        )
    assert str(raised.value).startswith(
        f"Claude Code's launch command is waiting for {description} in its terminal"
    )
    assert prompt in str(raised.value)
    assert raised.value.awaits_answer is awaits_answer
    assert len(captures) == 2


def test_wait_for_claude_prompt_ready_prefers_a_rendered_prompt_over_a_link(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An address left in scrollback is not a sign-in gate once the input box is up."""
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._capture_pane",
        lambda socket_path, tmux_target, *, join_wrapped=False: _SIGN_IN_PANE + _READY_PANE,
    )
    claude_native_bridge._wait_for_claude_prompt_ready(
        "/tmp/example/tmux.sock",
        "claude:0.0",
        timeout_s=30.0,
    )


def test_wait_for_claude_prompt_ready_reports_the_exit_when_pane_dead(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A dead pane is reported as an exit, and gets no slow-boot extension.

    Guards the widening: the extension must key on an *affirmative*
    liveness signal, so a crashed boot (whose pane persists via
    ``keep_alive_after_exit``, final output still capturable) surfaces
    at the base budget exactly as fast as before — with the crash tail
    attached — rather than stalling to the slow-boot cap.

    It must also say what happened. Reporting an exited terminal as
    "did not become ready ... input prompt never rendered" describes a
    box that never mounted, which reads as a rendering bug; the pane's
    wait-status is what tells a clean quit from a crash.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._capture_pane",
        lambda socket_path, tmux_target: _BOOTING_PANE,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._claude_pane_state",
        lambda socket_path, tmux_target: claude_native_bridge._ClaudePaneState(
            False, exited=True, exit_status="0"
        ),
    )
    started = time.monotonic()
    with pytest.raises(claude_native_bridge.ClaudeTerminalExited) as excinfo:
        claude_native_bridge._wait_for_claude_prompt_ready(
            "/tmp/example/tmux.sock",
            "claude:0.0",
            timeout_s=0.0,
        )
    # Well under the slow-boot cap: no extension happened.
    assert time.monotonic() - started < 5.0
    message = str(excinfo.value)
    assert "has exited (status 0)" in message
    assert "did not become ready" not in message
    assert "connecting to host" in message
    assert excinfo.value.exit_status == "0"


def test_wait_for_claude_prompt_ready_slow_boot_wait_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The liveness extension is capped: a never-ready live pane still fails.

    A pane can be alive yet never mount the composer (e.g. a TUI parked
    on a surface the gate cannot see). The hard cap keeps the wait — and
    the turn — bounded, and the error reports the seconds actually
    waited so the extension is visible in diagnostics.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._capture_pane",
        lambda socket_path, tmux_target: _BOOTING_PANE,
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._claude_pane_state",
        lambda socket_path, tmux_target: claude_native_bridge._ClaudePaneState(True),
    )
    monkeypatch.setattr(claude_native_bridge, "_TMUX_READY_SLOW_BOOT_TIMEOUT_S", 0.4)
    started = time.monotonic()
    with pytest.raises(claude_native_bridge.ClaudePromptTimeout) as excinfo:
        claude_native_bridge._wait_for_claude_prompt_ready(
            "/tmp/example/tmux.sock",
            "claude:0.0",
            timeout_s=0.0,
        )
    waited = time.monotonic() - started
    assert 0.4 <= waited < 5.0
    assert "did not become ready" in str(excinfo.value)


@pytest.mark.parametrize("alive", [True, None])
@pytest.mark.parametrize("probe_duration", [0.0, 2.0])
def test_readiness_throttles_liveness_without_delaying_ready_composer(
    monkeypatch: pytest.MonkeyPatch, alive: bool | None, probe_duration: float
) -> None:
    clock = _VirtualClock()
    captures: list[float] = []
    probes: list[tuple[float, float]] = []

    def capture(socket_path: str, tmux_target: str) -> str:
        captures.append(clock.monotonic())
        return _READY_PANE if clock.monotonic() >= 6.5 else _BOOTING_PANE

    def probe(socket_path: str, tmux_target: str) -> claude_native_bridge._ClaudePaneState:
        started = clock.monotonic()
        clock.sleep(probe_duration)
        probes.append((started, clock.monotonic()))
        return claude_native_bridge._ClaudePaneState(alive)

    monkeypatch.setattr(claude_native_bridge, "time", clock)
    monkeypatch.setattr(claude_native_bridge, "_CLAUDE_READY_POLL_INTERVAL_S", 0.25)
    monkeypatch.setattr(claude_native_bridge, "_capture_pane", capture)
    monkeypatch.setattr(claude_native_bridge, "_claude_pane_state", probe)

    claude_native_bridge._wait_for_claude_prompt_ready("/tmp/sock", "main", timeout_s=1.0)

    assert len(probes) >= 2
    assert probes[0][0] == 1.0
    assert all(
        started - previous_end >= 1.0 for (_, previous_end), (started, _) in pairwise(probes)
    )
    assert captures[-2:] == [6.25, 6.5]


@pytest.mark.parametrize("alive", [True, None])
def test_readiness_stops_at_deadline_between_liveness_probes(
    monkeypatch: pytest.MonkeyPatch, alive: bool | None
) -> None:
    clock = _VirtualClock()
    probe = Mock(return_value=claude_native_bridge._ClaudePaneState(alive))
    monkeypatch.setattr(claude_native_bridge, "time", clock)
    monkeypatch.setattr(claude_native_bridge, "_CLAUDE_READY_POLL_INTERVAL_S", 0.25)
    monkeypatch.setattr(claude_native_bridge, "_TMUX_READY_SLOW_BOOT_TIMEOUT_S", 0.75)
    monkeypatch.setattr(claude_native_bridge, "_capture_pane", lambda *_: _BOOTING_PANE)
    monkeypatch.setattr(claude_native_bridge, "_claude_pane_state", probe)

    with pytest.raises(claude_native_bridge.ClaudePromptTimeout):
        claude_native_bridge._wait_for_claude_prompt_ready("/tmp/sock", "main", timeout_s=0.0)

    assert clock.monotonic() == 0.75
    probe.assert_called_once()


@pytest.mark.parametrize("alive", [True, None])
def test_readiness_detects_dead_pane_on_next_liveness_probe(
    monkeypatch: pytest.MonkeyPatch, alive: bool | None
) -> None:
    clock = _VirtualClock()
    probe = Mock(
        side_effect=[
            claude_native_bridge._ClaudePaneState(alive),
            claude_native_bridge._ClaudePaneState(False, exited=True, exit_status="0"),
        ]
    )
    monkeypatch.setattr(claude_native_bridge, "time", clock)
    monkeypatch.setattr(claude_native_bridge, "_CLAUDE_READY_POLL_INTERVAL_S", 0.25)
    monkeypatch.setattr(claude_native_bridge, "_capture_pane", lambda *_: _BOOTING_PANE)
    monkeypatch.setattr(claude_native_bridge, "_claude_pane_state", probe)

    with pytest.raises(claude_native_bridge.ClaudePromptTimeout):
        claude_native_bridge._wait_for_claude_prompt_ready("/tmp/sock", "main", timeout_s=0.5)

    assert clock.monotonic() == 1.5
    assert probe.call_count == 2


def test_claude_pane_state_distinguishes_dead_pane_from_unanswered_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    ``_claude_pane_state`` answers only from a responsive tmux server.

    An affirmed ``#{pane_dead}`` ``0`` is alive; an affirmed ``1`` is dead
    and carries ``#{pane_dead_status}`` so a clean quit (``"0"``) is
    distinguishable from a crash. A failed query (non-zero exit — unknown
    target, dead server) is dead. A probe that gets no answer within its
    budget — a tmux server starved by the same load that makes a boot
    slow — is inconclusive (``None``), so it cannot cut a slow-boot wait
    short. The probe gets the shared tmux budget, not a bespoke 1s a
    starved server outlasts.

    An answer carrying no usable flag is inconclusive too. The conditional
    format reports an unresolved target explicitly, even though tmux exits 0.
    """
    responses: dict[str, Any] = {}

    def fake_run(cmd: list[str], **kwargs: Any) -> SimpleNamespace:
        assert kwargs["timeout"] == claude_native_bridge._TMUX_SEND_TIMEOUT_S
        assert "display-message" in cmd
        assert "#{?pane_id,#{pane_dead} #{pane_dead_status},missing}" in cmd
        outcome = responses["outcome"]
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    monkeypatch.setattr("subprocess.run", fake_run)

    def state(**kwargs: Any) -> claude_native_bridge._ClaudePaneState:
        responses["outcome"] = SimpleNamespace(stderr="", **kwargs)
        return claude_native_bridge._claude_pane_state("/tmp/sock", "claude:0.0")

    assert state(returncode=0, stdout="0 \n") == (True, False, None)
    assert state(returncode=0, stdout="1 0\n") == (False, True, "0")
    assert state(returncode=0, stdout="1 137\n") == (False, True, "137")
    # Dead, but tmux has not recorded a wait-status yet.
    assert state(returncode=0, stdout="1 \n") == (False, True, None)
    # A rejected query ends the wait without claiming the process exited.
    assert state(returncode=1, stdout="") == (False, False, None)
    assert state(returncode=0, stdout="missing\n") == (False, False, None)
    # Answered, but said nothing about the pane.
    assert state(returncode=0, stdout="\n") == (None, False, None)
    assert state(returncode=0, stdout="what\n") == (None, False, None)

    responses["outcome"] = subprocess.TimeoutExpired(cmd="tmux", timeout=1.0)
    assert claude_native_bridge._claude_pane_state("/tmp/sock", "claude:0.0") == (
        None,
        False,
        None,
    )

    responses["outcome"] = OSError("could not spawn tmux")
    assert claude_native_bridge._claude_pane_state("/tmp/sock", "claude:0.0") == (
        None,
        False,
        None,
    )


def test_wait_for_claude_prompt_ready_survives_unanswered_liveness_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An unanswered liveness probe does not end the slow-boot extension.

    The probe goes unanswered precisely when the tmux server is starved
    by the load that made the boot slow in the first place. Reading that
    as death would abort the extension at the base budget and re-drop
    the first prompt; only an affirmative ``#{pane_dead}`` ``1`` (or the
    hard cap) may stop the wait.
    """
    frames = iter([_BOOTING_PANE, _BOOTING_PANE, _READY_PANE])
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._capture_pane",
        lambda socket_path, tmux_target: next(frames, _READY_PANE),
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._claude_pane_state",
        lambda socket_path, tmux_target: claude_native_bridge._ClaudePaneState(None),
    )
    # timeout_s=0.0 exhausts the base budget on the first poll, so a
    # successful return proves the inconclusive probe kept the wait going.
    claude_native_bridge._wait_for_claude_prompt_ready(
        "/tmp/example/tmux.sock",
        "claude:0.0",
        timeout_s=0.0,
    )


@pytest.mark.parametrize("operation", ["advertisement", "readiness", "capture", "send"])
def test_cancelled_injection_stops_before_polling_or_typing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    cancelled = threading.Event()
    cancelled.set()
    run = Mock(side_effect=AssertionError("cancelled injection invoked tmux"))
    monkeypatch.setattr("subprocess.run", run)
    with claude_native_bridge.cancellable_injection(cancelled):
        with pytest.raises(claude_native_bridge.ClaudeInjectionCancelled):
            if operation == "advertisement":
                claude_native_bridge._wait_for_tmux_info(tmp_path, timeout_s=30)
            elif operation == "readiness":
                claude_native_bridge._wait_for_claude_prompt_ready(
                    "/tmp/sock", "main", timeout_s=30
                )
            elif operation == "capture":
                claude_native_bridge._capture_pane("/tmp/sock", "main")
            else:
                claude_native_bridge._run_tmux("/tmp/sock", "send-keys", "Enter")
    run.assert_not_called()
    claude_native_bridge._check_injection_cancelled()


# ── _hook_record_from_jsonl_record: background_task_count ────────────────────


def test_hook_record_stop_counts_only_running_background_tasks() -> None:
    """Terminal-status entries are excluded so a finished shell can't over-count.

    Claude Code retains finished/stopped shells in the ``background_tasks``
    array (claude-code #67895/#59456/#14049). Counting the raw length would
    keep the "N background tasks still running" indicator lit after they exit,
    so only non-terminal entries are counted — and an unknown/absent status
    counts as running so a genuinely-live shell is never dropped.
    """
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "Stop",
                "background_tasks": [
                    {"id": "a", "type": "shell", "status": "running"},
                    {"id": "b", "type": "shell", "status": "completed"},
                    {"id": "c", "type": "shell", "status": "failed"},
                    {"id": "d", "type": "shell", "status": "stopped"},
                    {"id": "e", "type": "shell", "status": "killed"},
                    # Unknown and absent statuses count as live (conservative —
                    # never under-count and re-hide a running shell).
                    {"id": "f", "type": "shell", "status": "queued"},
                    {"id": "g", "type": "shell"},
                ],
            }
        )
    )
    assert record.event_name == "Stop"
    # running + queued + no-status = 3; completed/failed/stopped/killed excluded.
    assert record.background_task_count == 3


def test_hook_record_stop_excludes_backgrounded_subagents() -> None:
    """Claude ``local_agent`` tasks belong to the sub-agent tally, not shell tally.

    The SDK task lifecycle uses ``local_bash`` and ``local_agent`` task types,
    including when Ctrl+B moves a foreground sub-agent into the background.
    Counting both here would show that child in ``BackgroundTaskIndicator`` and
    ``SubagentTaskIndicator`` at the same time.
    """
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "Stop",
                "background_tasks": [
                    {
                        "id": "bash-task",
                        "type": "local_bash",
                        "status": "running",
                        "description": "Watch tests",
                        "command": "pytest -f",
                    },
                    {
                        "id": "agent-task",
                        "type": "local_agent",
                        "status": "running",
                        "description": "Review the change",
                    },
                ],
            }
        )
    )

    assert record.background_task_count == 1
    assert record.background_tasks == [
        {
            "id": "bash-task",
            "type": "local_bash",
            "status": "running",
            "description": "Watch tests",
            "command": "pytest -f",
        }
    ]


def test_hook_record_stop_all_background_tasks_terminal_counts_zero() -> None:
    """Every shell finished → count is 0, dropping the indicator."""
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "Stop",
                "background_tasks": [
                    {"id": "a", "type": "shell", "status": "completed"},
                    {"id": "b", "type": "shell", "status": "killed"},
                ],
            }
        )
    )
    assert record.background_task_count == 0


def test_hook_record_stop_without_background_tasks() -> None:
    """
    ``Stop`` without ``background_tasks`` → ``background_task_count`` is 0.
    """
    record = _hook_record_from_jsonl_record(_make_jsonl_record({"hook_event_name": "Stop"}))
    assert record.event_name == "Stop"
    assert record.background_task_count == 0


def test_hook_record_non_stop_event_has_zero_background_tasks() -> None:
    """
    Non-Stop events always have ``background_task_count == 0``.
    """
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "PostToolUse",
                "tool_name": "Bash",
            }
        )
    )
    assert record.background_task_count == 0


def test_hook_record_stop_collects_background_task_detail() -> None:
    """``Stop`` populates ``background_tasks`` with the running shells' detail.

    The detail list backs the UI's per-shell display. It carries only the
    still-running shells (matching the count), each trimmed to the display
    fields; terminal entries and non-dict junk drop out of the detail even
    though the junk still counts.
    """
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "Stop",
                "background_tasks": [
                    {
                        "id": "a",
                        "type": "shell",
                        "status": "running",
                        "description": "Wait for CI",
                        "command": "sleep 120",
                    },
                    {"id": "b", "status": "completed", "description": "done"},  # terminal
                    {"id": "c", "status": "running"},  # partial, still running
                    "garbage",  # non-dict: counts, but no detail
                ],
            }
        )
    )
    # running + partial + garbage = 3 counted; only the 2 dicts yield detail.
    assert record.background_task_count == 3
    assert record.background_tasks == [
        {
            "id": "a",
            "type": "shell",
            "status": "running",
            "description": "Wait for CI",
            "command": "sleep 120",
        },
        {"id": "c", "status": "running"},
    ]


def test_hook_record_stop_background_tasks_none_when_no_usable_detail() -> None:
    """A count with no dict entries leaves ``background_tasks`` ``None``.

    A non-dict entry counts as running (never under-count) but yields no
    detail, so the field stays ``None`` rather than an empty list.
    """
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record({"hook_event_name": "Stop", "background_tasks": ["garbage", 123]})
    )
    assert record.background_task_count == 2
    assert record.background_tasks is None


def test_hook_record_stop_background_task_fields_are_truncated() -> None:
    """Over-long detail fields are clamped so a payload can't bloat the event."""
    long_value = "x" * 5000
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record(
            {
                "hook_event_name": "Stop",
                "background_tasks": [
                    {
                        "id": "a",
                        "status": "running",
                        "description": long_value,
                        "command": long_value,
                    }
                ],
            }
        )
    )
    assert record.background_tasks is not None
    task = record.background_tasks[0]
    assert len(task["description"]) == _BACKGROUND_TASK_FIELD_MAX_CHARS
    assert len(task["command"]) == _BACKGROUND_TASK_FIELD_MAX_CHARS


def test_hook_record_non_stop_event_has_no_background_task_detail() -> None:
    """Non-Stop events never carry ``background_tasks`` detail."""
    record = _hook_record_from_jsonl_record(
        _make_jsonl_record({"hook_event_name": "PostToolUse", "tool_name": "Bash"})
    )
    assert record.background_tasks is None


# ── /model switching + pane readiness ───────────────────────────────────

#: Claude Code's interactive ``/model`` picker. Omnigent never drives it —
#: it types ``/model <id>`` — but a picker the person opened by hand covers
#: the input box, so the readiness gate has to recognise it.
_MODEL_PICKER_PANE = """\
  Select model
  Switch between Claude models. Your pick becomes the default for new sessions.
    1. Default (recommended)         Use the default model (currently Opus 4.8) · $5/$25 per Mtok
    2. databricks-claude-opus-4-8    Custom Opus model
  ❯ 3. databricks-claude-sonnet-5 ✔  Custom Sonnet model
    4. Haiku                         Haiku 4.5 · Fastest for quick answers · $1/$5 per Mtok
  ● High effort (default) ←/→ to adjust
  Enter to set as default · s to use this session only · Esc to cancel
"""

# The ``/effort`` confirmation, as Claude Code 2.1.222 renders it: the same
# component as "Switch model?", titled for what is being switched.
_EFFORT_DIALOG_PANE = """\
  ⎿  Running /effort high
╭──────────────────────────────────────────────────────────╮
│ Change effort level?                                     │
│ Your next response will be slower and use more tokens    │
│                                                          │
│ This conversation is cached for the current effort level. │
│ Switching to high means the full history gets re-read on  │
│ your next message.                                       │
│                                                          │
│ ❯ 1. Yes, switch to high                                 │
│   2. No, go back                                         │
╰──────────────────────────────────────────────────────────╯
"""

# A tool permission prompt. It can render mid-turn, while a confirm watch is
# still polling, and its default answer approves the tool — so a stray Enter
# has to stay off it.
_PERMISSION_PROMPT_PANE = """\
╭──────────────────────────────────────────────────────────╮
│ Bash command                                             │
│                                                          │
│ rm -rf build                                             │
│                                                          │
│ Do you want to proceed?                                  │
│ ❯ 1. Yes                                                 │
│   2. Yes, and don't ask again for rm commands in ~/repo   │
│   3. No, and tell Claude what to do differently (esc)     │
╰──────────────────────────────────────────────────────────╯
"""

_IDLE_PANE = """\
  ⎿  Set model to Sonnet 5 and saved as your default for new sessions
──────────────────────────────
❯
──────────────────────────────
  ? for shortcuts
"""

# The ctrl+r prompt-history search, as Claude Code 2.1.231 renders it. Its
# selected row carries the composer's ❯ glyph above the filter box's frame
# rule, so the readiness scan alone reads it as a mounted input box.
_REVERSE_SEARCH_PANE = """\
  Search prompts · everywhere
  ↑ 23m ago  When I run a claude code session in O…
    4m ago   continue
  ❯ 1m ago   [Pasted text #1 +22 lines]
  ╭──────────────────────────────────────────────╮
  │ ⌕ Filter history…                            │
  ╰──────────────────────────────────────────────╯
  ↑/↓ to nav · Enter to use · Esc to cancel · ctrl+s to scope
"""

# The same search as Claude Code 2.1.295 draws it mid-reply, under the
# full-width rule that replaces the input box. Widths shortened.
_OVERLAY_REVERSE_SEARCH_PANE = """\
✢ Jitterbugging… (29s · ↓ 50 tokens)
──────────────────────────────────────────────────────────────────────
  Search prompts · everywhere
                                  ╭──────────────────────────────╮
                                  │ Write a long reply.          │
  ❯ 24s ago  Write a long reply.  ╰──────────────────────────────╯
  ╭──────────────────────────────────────────────────────────────╮
  │ ⌕ Filter history…                                            │
  ╰──────────────────────────────────────────────────────────────╯
  ↑/↓ to navigate · Enter to use · Esc to cancel · ctrl+s to scope
"""

# The same ctrl+r search as Claude Code 2.1.212 renders it: the search rides
# the framed composer as its filter field, so the frame and ❯ glyph read
# exactly like a free input box — only the lowercase footer under the
# closing rule tells it apart. Typing filters history; Enter replays an
# old prompt.
_INLINE_REVERSE_SEARCH_PANE = """\
❯ hello history entry
  ⎿  Not logged in · Please run /login
──────────────────────────────
❯ 
──────────────────────────────
  search prompts:   ⏸ manual mode on · ← for agents
"""

# The same inline search in a narrow pane: the footer's left cell wraps
# ("search" / "prompts:") with the right column's text interleaved, so no
# single row carries the whole marker.
_INLINE_REVERSE_SEARCH_WRAPPED_PANE = """\
❯ hello history entry
──────────────────────────────
❯ 
──────────────────────────────
  search        ⏸ manual mode on · gh auth login fo
  prompts:
  ✘ Auto-update failed · Try claude doctor or npm …
"""

# The same inline search with a filter that matches nothing — the footer
# switches to "no matching prompt: <filter>", the only visible difference.
_INLINE_REVERSE_SEARCH_NO_MATCH_PANE = """\
❯ hello history entry
──────────────────────────────
❯ 
──────────────────────────────
  no matching prompt: usr-2-injected  ⏸ manual mode on
"""

# Shell mode, as Claude Code 2.1.240 renders it: typing ``!`` at an empty
# composer swaps the ``❯`` glyph for ``!`` and everything typed there runs
# as a bash command. Note the ``❯`` echoes left in the transcript above —
# the pane still contains the glyph, which is why the injectable state has
# to be read off the framed composer row rather than found anywhere.
_SHELL_MODE_PANE = """\
❯ /resume
  ⎿  Resume cancelled
──────────────────────────────
!
──────────────────────────────
  ! for shell mode
"""

# The rewind dialog, which Claude Code opens on the double Escape its own
# shortcuts panel advertises as "double tap esc to clear input". It draws
# over the composer, and its Enter restores a checkpoint — so an injected
# message is swallowed and a rewind committed in its place. Its
# ``❯ (current)`` row carries the glyph without the input box's frame.
_REWIND_PANE = """\
❯ /resume
  ⎿  Resume cancelled
──────────────────────────────
  Rewind
  Restore the code and/or conversation to the point before…
   ↑ 3 more above
    /config
    No code changes
  ❯ (current)
  Enter to continue · Esc to cancel
"""

# A settings panel (``/config``), standing in for the family of panels a
# person can open from the terminal and leave up — ``/help``, ``/resume``,
# ``/bashes``. None of them prints a string an allow-list could have known
# in advance; all of them replace the input box and close on Escape.
_SETTINGS_PANEL_PANE = """\
❯ /config
  ╭──────────────────────────────╮
  │ ⌕ Search settings…           │
  ╰──────────────────────────────╯
     Verbose output                     false
     Default permission mode            Manual
   ↓ 22 more below
   Type to filter · Enter/↓ to select · ↑ to tabs · Esc to clear
"""

# The details panel of a background shell, opened from the task indicator
# below the input box. It replaces the input box, and its footer joins the
# keys that close it into one hint: "Esc/Enter/Space to close".
_TASK_DETAILS_PANE = """\
⏺ Started the build in the background.
──────────────────────────────
  Shell details
  Status:   running
  Runtime:  4m 12s
  Command:  make test
  Output:
  No output available
  ← to go back · Esc/Enter/Space to close · x to stop
"""

_DETAILED_TRANSCRIPT_PANE = """\
● The checks passed.
────────────────────────────────────────────────────────────────────────────────
  Showing detailed transcript · ctrl+o to toggle · ? for shortcuts          verbose
"""
_WRAPPED_DETAILED_TRANSCRIPT_PANE = _DETAILED_TRANSCRIPT_PANE.replace(
    "ctrl+o to toggle", "ctrl+o to\n  toggle"
)
# Claude Code 2.1.325 lists scroll and open-in-editor keys in the same footer.
_SCROLL_DETAILED_TRANSCRIPT_PANE = _DETAILED_TRANSCRIPT_PANE.replace(
    "ctrl+o to toggle · ? for shortcuts",
    "ctrl+o to toggle · ↑↓ scroll · v to open in code · ? for shortcuts",
)

# A sliver-height pane holding a multi-line draft: Claude Code renders the
# box's opening rule and the draft's first row, then runs out of screen —
# the closing rule never makes it on. The composer is live, so requiring
# that closing rule would read an injectable pane as covered.
_SLIVER_MULTILINE_DRAFT_PANE = """\
⏺ done
──────────────────────────────
❯ line one
"""

# The expanded ``?`` shortcuts panel: the composer above it is fully usable,
# and its "! for shell mode" row is why occupancy is read off the composer
# row — matching that string would send Escape at an injectable pane.
_SHORTCUTS_PANEL_PANE = """\
──────────────────────────────
❯
──────────────────────────────
  ! for shell mode        double tap esc to clear input
  / for commands          shift + tab to auto-accept edits
"""


def _picker_bridge_dir(tmp_path: Path) -> Path:
    """
    Create a bridge dir advertising a tmux pane.

    :param tmp_path: Per-test temp directory.
    :returns: The bridge directory.
    """
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )
    return bridge_dir


class _VirtualClock:
    """Clock whose ``sleep`` advances ``monotonic`` instead of blocking.

    The dialog-confirm poll runs off ``monotonic``, so a no-op ``sleep``
    alone would leave it spinning for its whole real-time budget.
    """

    def __init__(self) -> None:
        self.now = 0.0

    def sleep(self, seconds: float) -> None:
        self.now += seconds

    def monotonic(self) -> float:
        return self.now

    def time(self) -> float:
        return self.now


def _fake_tmux(
    monkeypatch: pytest.MonkeyPatch,
    panes: list[str],
) -> list[list[str]]:
    """
    Patch tmux so sends are recorded and captures walk *panes*.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param panes: Pane frames to return in order; the last one repeats.
    :returns: The list send-keys invocations are appended to (argv tails).
    """
    sends: list[list[str]] = []
    frames = list(panes)

    def _fake_run_tmux(socket_path: str, *args: str) -> None:
        del socket_path
        sends.append(list(args))

    def _fake_capture(socket_path: str, tmux_target: str) -> str:
        del socket_path, tmux_target
        return frames.pop(0) if len(frames) > 1 else frames[0]

    monkeypatch.setattr(claude_native_bridge, "_run_tmux", _fake_run_tmux)
    monkeypatch.setattr(claude_native_bridge, "_capture_pane", _fake_capture)
    monkeypatch.setattr(claude_native_bridge, "time", _VirtualClock())
    return sends


class _EditableComposer:
    """Claude Code's input box, editing a multi-line draft as the real one does.

    Measured on Claude Code 2.1.287: Ctrl+K deletes to the end of the line,
    or the line break when the cursor is already there; Ctrl+U does the same
    towards the start; Ctrl+A moves to the start of the line. Each line of
    the draft renders as its own row of the box.
    """

    _RULE = "──────────────────────────────"

    def __init__(
        self,
        draft: str,
        *,
        cursor: int,
        visible_rows: int | None = None,
        pane_rows: int | None = None,
        box_rows: int | None = None,
        unavailable_clear_captures: int = 0,
        swallowed_enters: int = 0,
    ) -> None:
        """
        :param draft: Text the person left in the box.
        :param cursor: Cursor offset into *draft*.
        :param visible_rows: When set, the pane is a sliver with room for this
            many lines under the box's opening rule. A draft that fits with
            the closing rule shows framed; a taller one is cut off at the
            bottom of the pane without it (the ``_SLIVER_MULTILINE_DRAFT_PANE``
            geometry). ``None`` shows the whole box.
        :param pane_rows: When set, the pane has this many lines and keeps the
            bottom of the screen in view, as Claude Code 2.1.309 does: a draft
            too tall for it scrolls the opening rule and glyph row off the top.
        :param box_rows: When set, the box wraps the draft at 24 columns and
            caps its height at this many rows, as Claude Code 2.1.332 does: a
            taller draft keeps its end under a "↑ N more" opening rule.
        :param unavailable_clear_captures: Captures that fail after clearing
            starts; readiness captures remain readable.
        :param swallowed_enters: Leading Enters ignored, leaving the draft in the box.
        """
        self.text = draft
        self.cursor = cursor
        self._visible_rows = visible_rows
        self._pane_rows = pane_rows
        self._box_rows = box_rows
        self._unavailable_clear_captures = unavailable_clear_captures
        self._swallowed_enters = swallowed_enters
        self._clearing_started = False
        self.submitted: list[str] = []
        self._paste_buffer = ""
        self._actions = {
            "\x1b[107;5u": self._kill_to_line_end,
            "\x1b[117;5u": self._kill_to_line_start,
            "\x1b[97;5u": self._move_to_line_start,
        }

    def install(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """Route the bridge's tmux calls to this box."""
        monkeypatch.setattr(claude_native_bridge, "_run_tmux", self._run_tmux)
        monkeypatch.setattr(claude_native_bridge, "_capture_pane", self._capture_pane)
        monkeypatch.setattr(claude_native_bridge, "time", _VirtualClock())
        # No Claude Code process runs behind this box for a repaint signal to reach.
        monkeypatch.setattr(claude_native_bridge, "_request_claude_repaint", lambda *_: 0)

    def _run_tmux(self, socket_path: str, *args: str) -> None:
        del socket_path
        if args[0] == "load-buffer":
            self._paste_buffer = Path(args[-1]).read_bytes().decode().replace("\r", "\n")
        elif args[0] == "paste-buffer":
            self._insert(self._paste_buffer)
        elif args[0] == "send-keys" and "-l" in args:
            keys = args[-1]
            while keys:
                sequence = next((seq for seq in self._actions if keys.startswith(seq)), None)
                if sequence is None:
                    self._insert(keys)
                    break
                self._actions[sequence]()
                keys = keys[len(sequence) :]
        elif args[0] == "send-keys" and args[-1] == "Space":
            self._clearing_started = True
            self._insert(" ")
        elif args[0] == "send-keys" and args[-1] == "Enter" and self._swallowed_enters:
            self._swallowed_enters -= 1
        elif args[0] == "send-keys" and args[-1] == "Enter":
            self.submitted.append(self.text)
            self.text, self.cursor = "", 0

    def _capture_pane(self, socket_path: str, tmux_target: str) -> str:
        del socket_path, tmux_target
        if self._clearing_started and self._unavailable_clear_captures:
            self._unavailable_clear_captures -= 1
            return ""
        lines = self.text.split("\n")
        if self._box_rows is not None:
            lines = [row for line in lines for row in textwrap.wrap(line, 24) or [""]]
        first, *rest = lines
        rows = [f"❯ {first}", *(f"  {row}" for row in rest)]
        if self._visible_rows is not None and len(rows) >= self._visible_rows:
            # The rows take every line the pane has: no closing rule.
            clipped = "\n".join(rows[: self._visible_rows])
            return f"⏺ done\n{self._RULE}\n{clipped}\n"
        opening = self._RULE
        if self._box_rows is not None and len(rows) > self._box_rows:
            hidden = len(rows) - self._box_rows
            opening, rows = f"─── ↑ {hidden} more {'─' * 16}", rows[hidden:]
        screen = ["⏺ done", opening, *rows, self._RULE, "  ? for shortcuts"]
        if self._pane_rows is not None:
            screen = screen[-self._pane_rows :]
        return "\n".join(screen[1:] if self._pane_rows is None else screen) + "\n"

    def _insert(self, text: str) -> None:
        self.text = self.text[: self.cursor] + text + self.text[self.cursor :]
        self.cursor += len(text)

    def _kill_to_line_end(self) -> None:
        if self.text[self.cursor : self.cursor + 1] == "\n":
            end = self.cursor + 1
        else:
            end = self.text.find("\n", self.cursor)
            end = len(self.text) if end == -1 else end
        self.text = self.text[: self.cursor] + self.text[end:]

    def _kill_to_line_start(self) -> None:
        if self.text[self.cursor - 1 : self.cursor] == "\n":
            start = self.cursor - 1
        else:
            start = self.text.rfind("\n", 0, self.cursor) + 1
        self.text = self.text[:start] + self.text[self.cursor :]
        self.cursor = start

    def _move_to_line_start(self) -> None:
        self.cursor = self.text.rfind("\n", 0, self.cursor) + 1


_STALE_MULTILINE_DRAFT = "STALE ONE\nSTALE TWO\nSTALE THREE"

# The guarantee holds for any cursor position: before the draft's first
# character, inside its middle line, and after its last character.
_STALE_DRAFT_CURSORS = pytest.mark.parametrize(
    "cursor",
    [0, len("STALE ONE\nSTA"), len(_STALE_MULTILINE_DRAFT)],
    ids=["cursor-at-start", "cursor-mid-draft", "cursor-at-end"],
)
# ``None`` shows the whole box. ``2`` is a sliver pane with room for two
# lines under the opening rule: a one-row draft shows framed, while the
# three-line draft is cut off without its closing rule, so a capture cannot
# tell how much of it lies below the pane.
_BOX_GEOMETRIES = pytest.mark.parametrize(
    "visible_rows", [None, 2], ids=["whole-box-on-screen", "sliver-pane"]
)


@_BOX_GEOMETRIES
@_STALE_DRAFT_CURSORS
@pytest.mark.parametrize(
    "draft",
    [_STALE_MULTILINE_DRAFT, _STALE_MULTILINE_DRAFT.replace("STALE TWO", "─────────")],
    ids=["plain-draft", "draft-with-rule"],
)
def test_inject_user_message_clears_every_line_of_a_leftover_draft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cursor: int,
    visible_rows: int | None,
    draft: str,
) -> None:
    """
    A multi-line draft left in the box is not submitted with the message.

    Clearing only the cursor's line leaves the draft's other lines in the
    box, and the paste then lands among them, so Enter would send the
    person's half-written draft as part of the web message. In a sliver
    pane the capture shows one row of the draft, so stopping after one
    clearing burst would likewise leave the hidden lines to be submitted.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    composer = _EditableComposer(draft, cursor=cursor, visible_rows=visible_rows)
    composer.install(monkeypatch)

    inject_user_message(bridge_dir, content="hello from the web")

    assert [text.strip() for text in composer.submitted] == ["hello from the web"]


@_BOX_GEOMETRIES
@_STALE_DRAFT_CURSORS
@pytest.mark.parametrize(
    "draft",
    [_STALE_MULTILINE_DRAFT, _STALE_MULTILINE_DRAFT.replace("STALE TWO", "─────────")],
    ids=["plain-draft", "draft-with-rule"],
)
def test_inject_slash_command_clears_every_line_of_a_leftover_draft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cursor: int,
    visible_rows: int | None,
    draft: str,
) -> None:
    """
    A multi-line draft left in the box is not submitted with a slash command.

    Otherwise the command becomes a line of the draft and Enter sends the
    draft plus ``/effort high`` to the model as a prompt instead of
    applying the setting. The sliver-pane case guards the same hidden lines
    as for a message.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    composer = _EditableComposer(draft, cursor=cursor, visible_rows=visible_rows)
    composer.install(monkeypatch)

    claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")

    assert composer.submitted == ["/effort high"]


@pytest.mark.parametrize(
    "inject",
    [
        lambda bridge_dir: inject_user_message(bridge_dir, content="hello from the web"),
        lambda bridge_dir: claude_native_bridge.inject_slash_command(
            bridge_dir, command="/effort high"
        ),
    ],
    ids=["web-message", "slash-command"],
)
def test_a_draft_the_clearing_budget_cannot_empty_is_refused_not_submitted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    inject: Callable[[Path], None],
) -> None:
    """
    Running out of clearing rounds refuses the injection instead of pasting.

    A pane with room for one row of the box shows one line of a four-line
    draft per round and never its closing rule, so after the budget a line
    is still in the box and no capture can prove otherwise. Pasting anyway
    would submit that leftover line with the message or command.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    composer = _EditableComposer("ONE\nTWO\nTHREE\nFOUR", cursor=0, visible_rows=1)
    composer.install(monkeypatch)

    with pytest.raises(claude_native_bridge.ClaudeComposerNotCleared, match="nothing was sent"):
        inject(bridge_dir)

    assert composer.submitted == []
    assert "FOUR" in composer.text, "The leftover line should still be the person's to deal with."


@pytest.mark.parametrize(
    ("inject", "expected"),
    [
        (
            lambda bridge_dir: inject_user_message(bridge_dir, content="hello from the web"),
            "hello from the web",
        ),
        (
            lambda bridge_dir: claude_native_bridge.inject_slash_command(
                bridge_dir, command="/effort high"
            ),
            "/effort high",
        ),
    ],
    ids=["web-message", "slash-command"],
)
@pytest.mark.parametrize(
    "unavailable_clear_captures",
    [1, claude_native_bridge._COMPOSER_CLEAR_MAX_ROUNDS + 1],
    ids=["one-failed-capture", "persistent-failed-captures"],
)
def test_unavailable_composer_capture_never_submits_the_leftover_draft(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    inject: Callable[[Path], None],
    expected: str,
    unavailable_clear_captures: int,
) -> None:
    """Retry a transient unreadable box; refuse when it stays unreadable."""
    bridge_dir = _picker_bridge_dir(tmp_path)
    composer = _EditableComposer(
        _STALE_MULTILINE_DRAFT,
        cursor=0,
        unavailable_clear_captures=unavailable_clear_captures,
    )
    composer.install(monkeypatch)

    if unavailable_clear_captures > 1:
        with pytest.raises(
            claude_native_bridge.ClaudeComposerNotCleared, match="nothing was sent"
        ):
            inject(bridge_dir)
        assert composer.submitted == []
        assert "STALE TWO\nSTALE THREE" in composer.text
    else:
        inject(bridge_dir)
        assert [text.strip() for text in composer.submitted] == [expected]


_TALL_DRAFT = "\n".join(f"STALE {idx}" for idx in range(30))


@pytest.mark.parametrize("after_preflight", [False, True], ids=["visible", "after-preflight"])
@pytest.mark.parametrize(
    "geometry", [{"pane_rows": 10}, {"box_rows": 3}], ids=["pane-clipped", "height-capped"]
)
@pytest.mark.parametrize("cursor", [0, len(_TALL_DRAFT)], ids=["cursor-at-start", "cursor-at-end"])
@pytest.mark.parametrize(
    ("inject", "expected"),
    [
        (
            lambda bridge_dir: inject_user_message(bridge_dir, content="hello from the web"),
            "hello from the web",
        ),
        (
            lambda bridge_dir: claude_native_bridge.inject_slash_command(
                bridge_dir, command="/effort high"
            ),
            "/effort high",
        ),
    ],
    ids=["web-message", "slash-command"],
)
def test_a_draft_taller_than_the_pane_is_cleared_before_delivery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    cursor: int,
    inject: Callable[[Path], None],
    expected: str,
    geometry: dict[str, int],
    after_preflight: bool,
) -> None:
    """
    Clear a tall draft even when it first appears after the preflight capture.

    Claude Code keeps the bottom of its screen in view, so the draft scrolls
    the box's opening rule and ``❯`` row off the top. Read as "no input box",
    the readiness gate waited out its budget and the turn failed as a
    terminal that never became ready.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    composer = _EditableComposer(_TALL_DRAFT, cursor=cursor, **geometry)
    composer.install(monkeypatch)
    monkeypatch.setattr(
        claude_native_bridge,
        "_claude_pane_state",
        lambda *_args: claude_native_bridge._ClaudePaneState(alive=True),
    )
    if after_preflight:
        capture = composer._capture_pane
        first_capture = True

        def capture_after_boot(socket_path: str, tmux_target: str) -> str:
            nonlocal first_capture
            if first_capture:
                first_capture = False
                return ""
            return capture(socket_path, tmux_target)

        monkeypatch.setattr(claude_native_bridge, "_capture_pane", capture_after_boot)

    inject(bridge_dir)

    assert [text.strip() for text in composer.submitted] == [expected]


@pytest.mark.parametrize("swallowed_enters", [0, 1], ids=["accepted", "first-enter-swallowed"])
@pytest.mark.parametrize("draft", ["", _TALL_DRAFT], ids=["empty-box", "leftover-draft"])
@pytest.mark.parametrize(
    "content",
    [
        "[System: sub-agent example finished (completed) — 1 result waiting in inbox. "
        "Call sys_read_inbox to collect.]",
        "Summarise the result for the user in two short paragraphs.\nDo you want to merge it?",
    ],
    ids=["sub-agent-wake-notice", "dialog-wording"],
)
def test_a_message_overflowing_a_capped_input_box_is_delivered(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    draft: str,
    content: str,
    swallowed_enters: int,
) -> None:
    """
    A message taller than the capped input box is submitted once its end shows.

    The box hides the ``❯`` row under a "↑ N more" rule, so the draft must be
    read from the visible rows for the paste to be seen, verified and, after a
    swallowed Enter, resubmitted.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    composer = _EditableComposer(
        draft, cursor=len(draft), box_rows=3, swallowed_enters=swallowed_enters
    )
    composer.install(monkeypatch)
    verified: list[bool] = []
    verify = claude_native_bridge._verify_submit_accepted

    def record_verification(*args: Any, **kwargs: Any) -> bool:
        verified.append(verify(*args, **kwargs))
        return verified[-1]

    monkeypatch.setattr(claude_native_bridge, "_verify_submit_accepted", record_verification)

    inject_user_message(bridge_dir, content=content)

    assert [text.strip() for text in composer.submitted] == [content]
    assert verified == [True]


@pytest.mark.parametrize("slash", [False, True], ids=["web-message", "slash-command"])
@pytest.mark.parametrize("cursor", [0, 8, 18], ids=["start", "middle", "end"])
@pytest.mark.parametrize("stale_frame", [False, True], ids=["plain", "previous-frame"])
@pytest.mark.parametrize("draft", ["", "ONE\nTWO\nTHREE\nFOUR"], ids=["empty", "hidden-draft"])
def test_delivery_expands_a_clipped_composer_until_submit_is_verified(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    slash: bool,
    cursor: int,
    draft: str,
    stale_frame: bool,
) -> None:
    """A tiny pane can hide the closing rule even after every draft line was cleared."""
    composer = _EditableComposer(draft, cursor=min(cursor, len(draft)), visible_rows=1)
    composer.install(monkeypatch)
    if stale_frame:
        capture = composer._capture_pane

        def capture_after_old_frame(socket_path: str, tmux_target: str) -> str:
            pane = capture(socket_path, tmux_target).removeprefix("⏺ done\n")
            return f"{composer._RULE}\n❯ previous message\n{pane}"

        monkeypatch.setattr(claude_native_bridge, "_capture_pane", capture_after_old_frame)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="120 6 latest\n", stderr=""),
    )
    sizes: list[str] = []

    def run_tmux(socket_path: str, *args: str, **kwargs: object) -> None:
        if args[0] == "resize-window":
            height = args[args.index("-y") + 1]
            sizes.append(height)
            composer._visible_rows = None if int(height) >= 24 else 1
        else:
            composer._run_tmux(socket_path, *args)

    verify = claude_native_bridge._verify_submit_accepted

    def verify_at_usable_height(*args: Any, **kwargs: Any) -> bool:
        assert composer._visible_rows is None
        return verify(*args, **kwargs)

    monkeypatch.setattr(claude_native_bridge, "_run_tmux", run_tmux)
    monkeypatch.setattr(claude_native_bridge, "_verify_submit_accepted", verify_at_usable_height)
    bridge_dir = _picker_bridge_dir(tmp_path)
    if slash:
        claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")
    else:
        inject_user_message(bridge_dir, content="hello from the web")

    assert [text.strip() for text in composer.submitted] == [
        "/effort high" if slash else "hello from the web"
    ]
    assert sizes == ["24", "6"]


_IDLE_COMPACT_NOTICE_PANE = """\
──────────────────────────────
❯ [idle-compact] 00000000-0000-0000-0000-000000000001: idle 60m with 900000 ctx tok
ens (example-model) -> sent /compact. Use /rewind if you need to return to a spec
ific earlier point.
  ▸▸ auto mode on (shift+tab to cycle)
"""


@pytest.mark.parametrize("slash", [False, True], ids=["web-message", "slash-command"])
@pytest.mark.parametrize("scenario", ["printed", "hidden-draft", "unresponsive", "scrollback"])
def test_idle_compact_notice_redraw_preserves_delivery_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, slash: bool, scenario: str
) -> None:
    """Printed terminal output clears on redraw; real drafts still need clearing."""
    draft = _TALL_DRAFT if scenario == "hidden-draft" else ""
    composer = _EditableComposer(draft, cursor=0)
    composer.install(monkeypatch)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(returncode=0, stdout="120 40 latest\n", stderr=""),
    )
    overlay = _IDLE_COMPACT_NOTICE_PANE
    if scenario == "hidden-draft":
        overlay = overlay.replace("❯ [idle-compact]", "❯ STALE 0\n  [idle-compact]")
    elif scenario == "scrollback":
        overlay += _composer_pane("stale\n  still unreadable after clearing")
    notice_visible = True
    operations: list[tuple[str, ...]] = []

    def run_tmux(socket_path: str, *args: str, **kwargs: object) -> None:
        nonlocal notice_visible, overlay
        operations.append(args)
        if args[0] == "send-keys" and args[-1] == "C-l":
            if scenario == "hidden-draft":
                assert "STALE" in composer.text, "Hidden draft lines must remain before redraw."
            if scenario != "unresponsive":
                notice_visible = False
        else:
            if args[-1] == "Space" and scenario in {"printed", "hidden-draft"}:
                # An incremental repaint erases the marker but leaves the wrapped output.
                overlay = "\n".join(
                    row.partition("[idle-compact]")[0] for row in overlay.splitlines()
                )
            composer._run_tmux(socket_path, *args)

    monkeypatch.setattr(claude_native_bridge, "_run_tmux", run_tmux)
    monkeypatch.setattr(
        claude_native_bridge,
        "_capture_pane",
        lambda *args: overlay if notice_visible else composer._capture_pane(*args),
    )
    bridge_dir = _picker_bridge_dir(tmp_path)

    def inject() -> None:
        if slash:
            claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")
        else:
            inject_user_message(bridge_dir, content="hello from the web")

    if scenario in {"unresponsive", "scrollback"}:
        with pytest.raises(
            claude_native_bridge.ClaudeComposerNotCleared, match="nothing was sent"
        ):
            inject()
        assert composer.submitted == []
        assert not any(args[0] in {"load-buffer", "paste-buffer"} for args in operations)
    else:
        inject()
        assert [text.strip() for text in composer.submitted] == [
            "/effort high" if slash else "hello from the web"
        ]
    assert sum(args[-1] == "C-l" for args in operations) == (scenario != "scrollback")


# Another process's output printed from the input row's cursor onward: it
# wrapped across the closing rule, so no key can delete it. In the second, a
# redraw of the input row already erased an idle-compaction notice's marker.
_PRINTED_OVER_BOX_PANES = {
    "launcher-warning": """\
──────────────────────────────
❯ Background token refresh failed: certificate expired. Troubleshooting step
s: 1. Renew the certificate, then send your message again.
  ? for shortcuts
""",
    "idle-compact-tail": """\
──────────────────────────────
❯
ens (example-model) -> sent /compact. Use /rewind if you need to return to a spec
ific earlier point.
  ? for shortcuts
""",
}


@pytest.mark.parametrize("slash", [False, True], ids=["web-message", "slash-command"])
@pytest.mark.parametrize("draft", ["", _STALE_MULTILINE_DRAFT], ids=["empty", "hidden-draft"])
@pytest.mark.parametrize("printed", list(_PRINTED_OVER_BOX_PANES))
# Where the repaint finds Claude Code: in the pane's process tree, only through
# the bridge's session (a launcher runs it outside that tree), or nowhere.
@pytest.mark.parametrize("repaint_reaches", ["pane-tree", "bridge-session", "nothing"])
def test_output_printed_over_the_input_box_is_repainted_before_refusing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    slash: bool,
    draft: str,
    printed: str,
    repaint_reaches: str,
) -> None:
    """Output another process printed over the box is repainted, not refused as a draft."""
    composer = _EditableComposer(draft, cursor=len(draft))
    composer.install(monkeypatch)
    bridge_dir = _picker_bridge_dir(tmp_path)
    covered = True
    repaints: list[str] = []

    def repaint(socket_path: str, tmux_target: str, session_bridge_dir: Path | None = None) -> int:
        nonlocal covered
        repaints.append(tmux_target)
        if repaint_reaches == "pane-tree" or (
            repaint_reaches == "bridge-session" and session_bridge_dir == bridge_dir
        ):
            covered = False
        return 1

    monkeypatch.setattr(claude_native_bridge, "_request_claude_repaint", repaint)
    monkeypatch.setattr(
        claude_native_bridge,
        "_capture_pane",
        lambda *args: (
            _PRINTED_OVER_BOX_PANES[printed] if covered else composer._capture_pane(*args)
        ),
    )

    message = "/effort high" if slash else "hello from the web"

    def inject() -> None:
        if slash:
            claude_native_bridge.inject_slash_command(bridge_dir, command=message)
        else:
            inject_user_message(bridge_dir, content=message)

    if repaint_reaches == "nothing":
        with pytest.raises(
            claude_native_bridge.ClaudeComposerNotCleared, match="nothing was sent"
        ):
            inject()
        assert message not in composer.text
        assert composer.submitted == []
    else:
        inject()
        assert [text.strip() for text in composer.submitted] == [message]
    assert len(repaints) == 1


@pytest.mark.parametrize("slash", [False, True], ids=["web-message", "slash-command"])
@pytest.mark.parametrize("recovery", ["resize", "notice-redraw"])
@pytest.mark.parametrize(
    ("pane", "error"),
    [
        (_PERMISSION_PROMPT_PANE, claude_native_bridge.ClaudeUserPromptPending),
        (_REVERSE_SEARCH_PANE, claude_native_bridge.ClaudePromptTimeout),
        ("unrecognized screen\n", claude_native_bridge.ClaudePromptTimeout),
    ],
    ids=["approval", "history-search", "unrecognized"],
)
def test_composer_recovery_rechecks_the_surface_before_typing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    slash: bool,
    recovery: str,
    pane: str,
    error: type[Exception],
) -> None:
    """A dialog exposed by recovery receives no clearing, paste or submit keystrokes."""
    composer = _EditableComposer("", cursor=0, visible_rows=1 if recovery == "resize" else None)
    composer.install(monkeypatch)
    monkeypatch.setattr(
        subprocess,
        "run",
        lambda *args, **kwargs: SimpleNamespace(
            returncode=0,
            stdout=f"120 {7 if recovery == 'resize' else 40} manual\nmanual\n",
            stderr="",
        ),
    )
    resized = False
    redrawn = False
    recovery_keys: list[str] = []

    def run_tmux(socket_path: str, *args: str, **kwargs: object) -> None:
        nonlocal resized, redrawn
        if args[0] == "resize-window":
            resized = args[args.index("-y") + 1] == "24"
        elif args[0] == "send-keys" and args[-1] == "C-l":
            redrawn = True
        elif resized or redrawn:
            assert args[0] == "send-keys" and args[-1] == "Escape"
            recovery_keys.append(args[-1])
        else:
            composer._run_tmux(socket_path, *args)

    monkeypatch.setattr(claude_native_bridge, "_run_tmux", run_tmux)
    monkeypatch.setattr(
        claude_native_bridge,
        "_capture_pane",
        lambda *args: (
            pane
            if resized or redrawn
            else _IDLE_COMPACT_NOTICE_PANE
            if recovery == "notice-redraw"
            else composer._capture_pane(*args)
        ),
    )
    monkeypatch.setattr(
        claude_native_bridge,
        "_claude_pane_state",
        lambda *_args: claude_native_bridge._ClaudePaneState(alive=None),
    )
    bridge_dir = _picker_bridge_dir(tmp_path)
    if pane == _REVERSE_SEARCH_PANE and not slash:
        error = claude_native_bridge.ClaudeTerminalDialog
    with pytest.raises(error):
        if slash:
            claude_native_bridge.inject_slash_command(
                bridge_dir, command="/effort high", ready_timeout_s=0.5
            )
        else:
            inject_user_message(bridge_dir, content="hello from the web", timeout_s=0.5)

    assert composer.submitted == []
    assert not resized
    assert redrawn == (recovery == "notice-redraw")
    if pane != _REVERSE_SEARCH_PANE:
        assert recovery_keys == []


def test_blank_rows_after_an_empty_glyph_row_count_as_a_cleared_box(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A whole box holding only blank rows below ``❯`` is empty: nothing can join the paste."""
    sends = _fake_tmux(monkeypatch, ["──────\n❯\n\n──────\n  ? for shortcuts\n"])

    claude_native_bridge._clear_composer(
        "/tmp/example/tmux.sock", "claude:0.0", bridge_dir=Path("/tmp/example/bridge")
    )

    assert sum(1 for send in sends if "-l" in send) == 1


def test_composer_box_reads_a_draft_scrolled_past_the_top_of_the_pane() -> None:
    """Only the closing rule shows: the rows above it are the draft's, the glyph row is gone."""
    pane = "  step 9\n  step 10\n\n  step 12\n──────\n  paste again to expand\n"

    assert claude_native_bridge._composer_row(pane) is None
    assert claude_native_bridge._composer_box(pane) == claude_native_bridge._ComposerBox(
        ["  step 9", "  step 10", "", "  step 12"], framed=False
    )
    assert claude_native_bridge._occupying_surface(pane) == "a draft taller than the terminal"


@pytest.mark.parametrize(
    "pane",
    [
        "● done\n  ⎿ output\n──────\n  ? for shortcuts\n",
        "  tool output\n  more output\n──────\n  Do you want to proceed?\n  ❯ 1. Yes\n    2. No\n",
        "\n".join(_REVERSE_SEARCH_PANE.splitlines()[:5]),
    ],
    ids=["transcript-row-above", "dialog-below-the-rule", "clipped-history-search"],
)
def test_composer_box_does_not_read_other_screens_as_a_scrolled_draft(pane: str) -> None:
    """A screen with transcript rows or a dialog under its rule is not a draft."""
    assert claude_native_bridge._composer_box(pane) is None
    assert claude_native_bridge._occupying_surface(pane) == claude_native_bridge._OVERLAY_SURFACE


@pytest.mark.parametrize(
    ("pane", "box"),
    [
        (
            "──────\n❯ one\n  two\n\n  four\n──────\n  ? for shortcuts\n",
            claude_native_bridge._ComposerBox(["❯ one", "  two", "", "  four"], framed=True),
        ),
        (
            "scrollback\n──────\n❯ one\n  two\n  three",
            claude_native_bridge._ComposerBox(["❯ one", "  two", "  three"], framed=False),
        ),
        (
            "──────\n❯ one\n  ──────\n  four\n──────\n  ? for shortcuts\n",
            claude_native_bridge._ComposerBox(["❯ one", "  ──────", "  four"], framed=True),
        ),
        (
            "──────\n❯ one\n  ──────",
            claude_native_bridge._ComposerBox(["❯ one", "  ──────"], framed=False),
        ),
        (
            "──────\nold output\n  ──────\n  ❯ one\n    ──────\n    four\n  ──────\n",
            claude_native_bridge._ComposerBox(["  ❯ one", "    ──────", "    four"], framed=True),
        ),
        ("──────\n  Change effort level?\n  ❯ 1. Yes, switch to low\n    2. No, go back\n", None),
        ("plain output, no box\n", None),
        (
            "──────\n\n❯ one\n──────\n  ? for shortcuts\n",
            claude_native_bridge._ComposerBox(["❯ one"], framed=True),
        ),
    ],
    ids=[
        "framed-with-blank-row",
        "closing-rule-off-screen",
        "rule-inside-draft",
        "rule-inside-clipped-draft",
        "indented-frame-with-earlier-rule",
        "dialog-selector",
        "no-box",
        "blank-row-under-the-opening-rule",
    ],
)
def test_composer_box_reads_every_row_of_the_input_box(
    pane: str, box: claude_native_bridge._ComposerBox | None
) -> None:
    """Every row of the live box counts, and a box cut off by the pane says so."""
    assert claude_native_bridge._composer_box(pane) == box
    if box is not None:
        assert claude_native_bridge._composer_row(pane) == box.rows[0]


def test_a_model_switch_types_the_argument_form_and_confirms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A model switch is ``/model <id>`` plus the confirm Enter.

    Accepted trade-off: the argument form also saves the pick as the person's
    global default for new sessions. The interactive picker avoided that write
    but needed ~35s of screen-scraping automation to drive.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    dialog = "  Switch model?\n  This will invalidate the prompt cache.\n"
    sends = _fake_tmux(
        monkeypatch,
        # Idle at the occupied-input check, then the typed command
        # renders, the submit pops the dialog, the accept clears it —
        # one capture per delivery stage.
        [
            _IDLE_PANE,
            _composer_pane("/model databricks-claude-sonnet-5"),
            dialog,
            dialog,
            _IDLE_PANE,
        ],
    )

    claude_native_bridge.inject_slash_command(
        bridge_dir,
        command="/model databricks-claude-sonnet-5",
        auto_confirm=True,
        confirm_hint=claude_native_bridge.SWITCH_MODEL_DIALOG_HINT,
    )

    assert [args[-1] for args in sends] == [
        "Space",
        _CLEAR_ONE_ROW_COMPOSER,
        "/model databricks-claude-sonnet-5",
        "Enter",
        # The "Switch model?" confirmation, once it actually rendered.
        "Enter",
    ]
    # The id must go through literally, not as a tmux key name.
    assert sends[2] == [
        "send-keys",
        "-l",
        "-t",
        "claude:0.0",
        "/model databricks-claude-sonnet-5",
    ]


def test_confirm_tui_dialog_polls_instead_of_sleeping_a_fixed_interval(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The confirm Enter waits for the dialog rather than racing it.

    The old fixed 0.3s sleep dropped the Enter on a warm session (the dialog
    took 1.861s), leaving it open until the next injection failed.
    """
    dialog = "  Switch model?\n"
    sends = _fake_tmux(monkeypatch, ["", "", dialog, _IDLE_PANE])

    assert (
        claude_native_bridge._confirm_tui_dialog(
            "/tmp/s.sock",
            "claude:0.0",
            hint=claude_native_bridge.SWITCH_MODEL_DIALOG_HINT,
        )
        is True
    )
    # Exactly one Enter: the dialog verifiably closed on the first press, so
    # neither a verify retry nor the blind fallback may add another.
    assert [args[-1] for args in sends] == ["Enter"]


def test_a_matched_hint_confirms_before_the_poll_times_out(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The watch presses the moment the dialog is on screen, then only
    captures long enough to see it close."""
    captures: list[int] = []
    dialog = "  Switch model?\n"
    frames = ["", dialog, _IDLE_PANE]

    def _fake_capture(socket_path: str, tmux_target: str) -> str:
        del socket_path, tmux_target
        captures.append(1)
        return frames[min(len(captures) - 1, len(frames) - 1)]

    monkeypatch.setattr(claude_native_bridge, "_run_tmux", lambda *a: None)
    monkeypatch.setattr(claude_native_bridge, "_capture_pane", _fake_capture)
    monkeypatch.setattr(claude_native_bridge, "time", _VirtualClock())

    assert (
        claude_native_bridge._confirm_tui_dialog(
            "/tmp/s.sock",
            "claude:0.0",
            hint=claude_native_bridge.SWITCH_MODEL_DIALOG_HINT,
        )
        is True
    )
    # Two watch captures (blank, dialog) + one verify capture (closed).
    assert len(captures) == 3


def test_a_dialog_whose_title_drifted_still_gets_the_blind_fallback_enter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A hint that never matches must not leave our own dialog open forever.

    Claude Code can rename a dialog between releases. Nothing recognisable is
    on screen, so the timeout Enter is the only thing that can close it — and
    on an idle pane it costs nothing.
    """
    drifted = "  Change the effort level?\n  This invalidates the cache.\n"
    sends = _fake_tmux(monkeypatch, [drifted])

    assert (
        claude_native_bridge._confirm_tui_dialog(
            "/tmp/s.sock",
            "claude:0.0",
            hint=claude_native_bridge.EFFORT_DIALOG_HINT,
            timeout_s=0.0,
        )
        is False
    )
    assert [args[-1] for args in sends] == ["Enter"]


def test_an_effort_dialog_rendering_late_is_still_confirmed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The warm-session race: the dialog renders seconds after the command.

    A fixed 0.3s sleep fired the Enter into an idle pane, and the dialog that
    arrived at ~1.9s stayed open — the person's next message was typed into the
    modal and swallowed. The watch has to outlive that settle.
    """
    sends = _fake_tmux(
        monkeypatch,
        [_IDLE_PANE, _IDLE_PANE, _EFFORT_DIALOG_PANE, _IDLE_PANE],
    )

    assert (
        claude_native_bridge._confirm_tui_dialog(
            "/tmp/s.sock",
            "claude:0.0",
            hint=claude_native_bridge.EFFORT_DIALOG_HINT,
        )
        is True
    )
    # One Enter, and only once the dialog was actually on screen.
    assert [args[-1] for args in sends] == ["Enter"]


@pytest.mark.parametrize(
    ("name", "foreign_pane"),
    [
        ("model picker", _MODEL_PICKER_PANE),
        ("permission prompt", _PERMISSION_PROMPT_PANE),
    ],
)
def test_a_foreign_dialog_rendering_during_the_watch_gets_no_enter(
    monkeypatch: pytest.MonkeyPatch,
    name: str,
    foreign_pane: str,
) -> None:
    """Someone else's dialog must never take our confirm Enter.

    Our dialog never pops, and mid-watch the person opens a ``/model`` picker
    (whose Enter rewrites their global default) or Claude asks for a tool
    permission (whose Enter approves it). Both stay untouched.
    """
    sends = _fake_tmux(monkeypatch, [_IDLE_PANE, _IDLE_PANE, foreign_pane])

    if name == "permission prompt":
        with pytest.raises(claude_native_bridge.ClaudeUserPromptPending):
            claude_native_bridge._confirm_tui_dialog(
                "/tmp/s.sock",
                "claude:0.0",
                hint=claude_native_bridge.EFFORT_DIALOG_HINT,
            )
    else:
        assert (
            claude_native_bridge._confirm_tui_dialog(
                "/tmp/s.sock",
                "claude:0.0",
                hint=claude_native_bridge.EFFORT_DIALOG_HINT,
            )
            is False
        )
    assert sends == []


def test_a_foreign_dialog_already_open_at_the_start_gets_no_enter(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The same protection when the foreign surface was up all along."""
    sends = _fake_tmux(monkeypatch, [_MODEL_PICKER_PANE])

    assert (
        claude_native_bridge._confirm_tui_dialog(
            "/tmp/s.sock",
            "claude:0.0",
            hint=claude_native_bridge.EFFORT_DIALOG_HINT,
            timeout_s=0.0,
        )
        is False
    )
    assert sends == []


def test_a_swallowed_confirm_enter_is_retried_while_the_dialog_persists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An Enter the busy TUI dropped is re-sent while the dialog stays up.

    The load that renders the dialog ~1.9s late also drops keystrokes
    mid-repaint. A single unverified Enter then leaves the dialog parked and
    every later delivery failing the readiness gate — the same wedge the poll
    fixed, one step later. Each retry fires only while the dialog is
    verifiably still on screen, so none can leak onto the returned composer.
    """
    sends = _fake_tmux(
        monkeypatch,
        [_EFFORT_DIALOG_PANE] * 6 + [_IDLE_PANE],
    )

    assert (
        claude_native_bridge._confirm_tui_dialog(
            "/tmp/s.sock",
            "claude:0.0",
            hint=claude_native_bridge.EFFORT_DIALOG_HINT,
        )
        is True
    )
    enters = [args[-1] for args in sends]
    assert enters == ["Enter", "Enter"], (
        f"Expected the swallowed Enter to be retried exactly once before the "
        f"dialog closed; got {enters}."
    )


def test_a_torn_capture_does_not_end_the_confirm_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An empty capture means "unknown", never "the dialog closed".

    ``capture-pane`` returns "" on a torn read under a busy repaint — the very
    load that swallows the Enter. If that blank frame ended the verify, the
    confirm would report success with the dialog still parked on the pane.
    """
    sends = _fake_tmux(
        monkeypatch,
        [
            _EFFORT_DIALOG_PANE,
            "",
            _EFFORT_DIALOG_PANE,
            "",
            _EFFORT_DIALOG_PANE,
            "",
            _EFFORT_DIALOG_PANE,
            _IDLE_PANE,
        ],
    )

    assert (
        claude_native_bridge._confirm_tui_dialog(
            "/tmp/s.sock",
            "claude:0.0",
            hint=claude_native_bridge.EFFORT_DIALOG_HINT,
        )
        is True
    )
    enters = [args[-1] for args in sends]
    assert enters == ["Enter", "Enter"], (
        f"A blank frame must keep the retry alive, not declare the dialog "
        f"closed after the first Enter; got {enters}."
    )


def test_a_dialog_that_never_closes_gives_up_instead_of_retrying_forever(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The confirm retry is bounded, so a stuck dialog can't hang the runner.

    Every Enter is swallowed and the dialog never leaves the pane — the
    unrecoverable case. The verify has to exhaust its budget and return,
    leaving the persisted session value as the fallback. An unbounded retry
    (a dropped deadline, or a torn-capture guard that never accepts a clean
    frame) would instead spin forever on the injection thread, and the two
    tests above would still pass because their dialogs do close.
    """
    clock = _VirtualClock()
    sends: list[list[str]] = []

    def _fake_run_tmux(socket_path: str, *args: str) -> None:
        del socket_path
        sends.append(list(args))

    monkeypatch.setattr(claude_native_bridge, "_run_tmux", _fake_run_tmux)
    # Nothing here ever clears the dialog, however many Enters arrive.
    monkeypatch.setattr(
        claude_native_bridge,
        "_capture_pane",
        lambda _s, _t: _EFFORT_DIALOG_PANE,
    )
    monkeypatch.setattr(claude_native_bridge, "time", clock)

    assert (
        claude_native_bridge._confirm_tui_dialog(
            "/tmp/s.sock",
            "claude:0.0",
            hint=claude_native_bridge.EFFORT_DIALOG_HINT,
        )
        is True
    )
    # Gave up within the accept budget instead of spinning.
    assert clock.now <= (
        claude_native_bridge._CONFIRM_DIALOG_ACCEPT_TIMEOUT_S
        + claude_native_bridge._CLAUDE_READY_POLL_INTERVAL_S
    ), f"the confirm verify ran {clock.now}s, past its accept budget"
    # And it did keep re-pressing while the dialog was verifiably still up.
    enters = [args[-1] for args in sends]
    assert len(enters) >= 2, f"the swallowed confirm Enter was never retried; got {enters}"


def test_a_slash_command_submit_waits_for_the_command_to_render(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The submit Enter is withheld until the typed command is in the box.

    The TUI coalesces rapid stdin bursts: an Enter arriving while it is still
    consuming the command folds in as a newline and the command sits unsent —
    while the persisted session value claims the switch applied.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    clock = _VirtualClock()
    pasted_at: float | None = None
    submitted_at: float | None = None
    draft_seen = False

    def _fake_run_tmux(socket_path: str, *args: str) -> None:
        nonlocal pasted_at, submitted_at
        del socket_path
        if args[-1] == "/effort high":
            pasted_at = clock.monotonic()
        elif args[-1] == "Enter":
            assert draft_seen, "Enter arrived before the typed command rendered"
            submitted_at = clock.monotonic()

    def _fake_capture(socket_path: str, tmux_target: str) -> str:
        nonlocal draft_seen
        del socket_path, tmux_target
        if pasted_at is None or submitted_at is not None:
            return _IDLE_PANE
        if clock.monotonic() - pasted_at < 0.3:
            return ""
        draft_seen = True
        return _composer_pane("/effort high")

    monkeypatch.setattr(claude_native_bridge, "_run_tmux", _fake_run_tmux)
    monkeypatch.setattr(claude_native_bridge, "_capture_pane", _fake_capture)
    monkeypatch.setattr(claude_native_bridge, "time", clock)

    claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")

    assert pasted_at is not None and submitted_at is not None
    assert submitted_at - pasted_at >= 0.3


def test_a_swallowed_slash_submit_enter_is_retried_while_the_draft_persists(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A submit Enter the busy TUI dropped is re-sent while the command sits.

    Without the retry the command stays drafted, the session's persisted
    effort diverges from the pane, and the next injection's C-u destroys the
    only evidence. Retries fire only while the command is verifiably still in
    the box, so none can reach the cleared composer or a dialog.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    tails: list[str] = []

    def _fake_capture(socket_path: str, tmux_target: str) -> str:
        del socket_path, tmux_target
        if "/effort high" in tails and tails.count("Enter") < 2:
            return _composer_pane("/effort high")
        return _IDLE_PANE

    monkeypatch.setattr(claude_native_bridge, "_run_tmux", lambda *args: tails.append(args[-1]))
    monkeypatch.setattr(claude_native_bridge, "_capture_pane", _fake_capture)
    monkeypatch.setattr(claude_native_bridge, "time", _VirtualClock())

    claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")

    assert tails == ["Space", _CLEAR_ONE_ROW_COMPOSER, "/effort high", "Enter", "Enter"], (
        f"Expected the swallowed submit Enter to be retried once; got {tails}."
    )


def test_a_slash_command_stuck_in_the_composer_fails_loud(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A command that never submits raises instead of reporting success.

    The runner turns this into a 503 and the persisted session value stays
    the authoritative fallback — an honest failure, not a silent divergence.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    _fake_tmux(monkeypatch, [_composer_pane("/effort high")])

    with pytest.raises(RuntimeError, match="was not delivered"):
        claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")


def test_a_slash_command_draft_that_never_renders_submits_blind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail-soft: an unidentifiable draft falls back to one unverified Enter.

    Some panes never render the typed command where the check can see it — a
    custom statusline holding the prompt glyph, or captures that stay torn.
    Its absence after Enter then proves nothing, so verification would pass
    trivially, and failing loud would break sessions that are working fine.
    Exactly one Enter, no retries, no raise: the pre-verification contract,
    which is the difference between this and the stuck-composer case above.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    # The composer never shows the command, so the draft is never identified.
    sends = _fake_tmux(monkeypatch, [_IDLE_PANE])

    claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")

    tails = [args[-1] for args in sends]
    assert tails == ["Space", _CLEAR_ONE_ROW_COMPOSER, "/effort high", "Enter"], (
        f"An unverifiable draft must submit blind exactly once; got {tails}."
    )


def test_an_effort_switch_with_a_swallowed_confirm_leaves_the_pane_usable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The reported wedge, end to end: the pane is injectable again afterwards.

    Live repro: a web effort switch had its confirm Enter dropped, the dialog
    stayed parked over the composer, and every later message failed the
    readiness gate with "terminal did not become ready within 30.0s". Driving
    the whole injection and then asserting that gate — not just counting
    Enters — is what ties both verified stages to the symptom people hit.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    tui = {"pane": _IDLE_PANE, "confirm_enters": 0}

    def _fake_run_tmux(socket_path: str, *args: str) -> None:
        del socket_path
        if "-l" in args:
            tui["pane"] = _composer_pane("/effort high")
        elif args[-1] == "Enter":
            if claude_native_bridge.EFFORT_DIALOG_HINT in tui["pane"]:
                tui["confirm_enters"] += 1
                # The first confirm Enter is swallowed; the retry lands.
                if tui["confirm_enters"] >= 2:
                    tui["pane"] = _IDLE_PANE
            else:
                tui["pane"] = _EFFORT_DIALOG_PANE  # the submit ran /effort

    monkeypatch.setattr(claude_native_bridge, "_run_tmux", _fake_run_tmux)
    monkeypatch.setattr(claude_native_bridge, "_capture_pane", lambda _s, _t: tui["pane"])
    monkeypatch.setattr(claude_native_bridge, "time", _VirtualClock())

    claude_native_bridge.inject_slash_command(
        bridge_dir,
        command="/effort high",
        auto_confirm=True,
        confirm_hint=claude_native_bridge.EFFORT_DIALOG_HINT,
    )

    assert tui["confirm_enters"] >= 2, "the swallowed confirm Enter was never retried"
    # The very check the next message's readiness gate runs — the parked
    # dialog used to fail it for 30s per message.
    assert claude_native_bridge.claude_pane_ready(bridge_dir) is True


def test_auto_confirm_without_a_dialog_hint_is_rejected(tmp_path: Path) -> None:
    """A confirm Enter with nothing to aim at is what hit foreign dialogs."""
    bridge_dir = _picker_bridge_dir(tmp_path)

    with pytest.raises(ValueError, match="confirm_hint"):
        claude_native_bridge.inject_slash_command(
            bridge_dir,
            command="/effort high",
            auto_confirm=True,
        )


def test_an_effort_injection_with_no_dialog_completes_without_hanging(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The no-dialog case: the fallback Enter lands on an empty prompt, harmlessly."""
    bridge_dir = _picker_bridge_dir(tmp_path)
    sends = _fake_tmux(
        monkeypatch,
        [_IDLE_PANE, _composer_pane("/effort high"), _IDLE_PANE],
    )

    claude_native_bridge.inject_slash_command(
        bridge_dir,
        command="/effort high",
        auto_confirm=True,
        confirm_hint=claude_native_bridge.EFFORT_DIALOG_HINT,
    )

    assert [args[-1] for args in sends] == [
        "Space",
        _CLEAR_ONE_ROW_COMPOSER,
        "/effort high",
        "Enter",
        "Enter",
    ]


_WRAPPED_BTW_PANE = "\n".join(
    [
        "▔" * 50,
        "    /btw do the checks pass?",
        "      Yes, the checks pass.",
        "    ↑/↓ to scroll · c to copy · f to fork · Esc to",
        "    close",
    ]
)


@pytest.mark.parametrize(
    ("occupied_pane", "after_preflight"),
    [
        (_REVERSE_SEARCH_PANE, False),
        (_INLINE_REVERSE_SEARCH_PANE, False),
        (_MODEL_PICKER_PANE, False),
        (_SHELL_MODE_PANE, False),
        (_SHELL_MODE_PANE, True),
        (_INLINE_REVERSE_SEARCH_PANE, True),
        (_REWIND_PANE, False),
        (_SETTINGS_PANEL_PANE, False),
        (_TASK_DETAILS_PANE, False),
        (_SETTINGS_PANEL_PANE, True),
        (_TASK_DETAILS_PANE, True),
        (_WRAPPED_BTW_PANE, False),
        (_WRAPPED_BTW_PANE, True),
        (_DETAILED_TRANSCRIPT_PANE, False),
        (_DETAILED_TRANSCRIPT_PANE, True),
        (_WRAPPED_DETAILED_TRANSCRIPT_PANE, False),
        (_SCROLL_DETAILED_TRANSCRIPT_PANE, False),
        (_SCROLL_DETAILED_TRANSCRIPT_PANE, True),
    ],
    ids=[
        "reverse-search",
        "inline-reverse-search",
        "model-picker",
        "shell-mode",
        "shell-mode-after-preflight",
        "inline-search-after-preflight",
        "rewind",
        "settings-panel",
        "task-details-panel",
        "settings-after-preflight",
        "task-details-after-preflight",
        "wrapped-quick-answer",
        "wrapped-quick-answer-after-preflight",
        "detailed-transcript",
        "detailed-transcript-after-preflight",
        "wrapped-detailed-transcript",
        "scroll-detailed-transcript",
        "scroll-detailed-transcript-after-preflight",
    ],
)
def test_inject_user_message_restores_an_occupied_input_box_first(
    occupied_pane: str,
    after_preflight: bool,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Anything occupying the composer is dismissed before typing.

    Whatever a person left up in the embedded terminal, injected
    keystrokes do not become a chat message: the ctrl+r search filters on
    them and replays an old prompt on Enter, the rewind dialog commits a
    checkpoint restore, a settings panel changes a setting, and shell mode
    hands the message to bash. The injection must dismiss the surface first
    with its documented key, restoring the empty input box, then
    deliver the message normally.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._CLAUDE_READY_POLL_INTERVAL_S", 0.01
    )
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    monkeypatch.setattr(claude_native_bridge, "time", _VirtualClock())
    captured: list[list[str]] = []
    first_capture = True
    # The surface covers the pane until its dismissal key; afterwards
    # the fake behaves like the live input box (paste deposits the
    # draft, Enter clears it).
    tui = {"pane": occupied_pane}
    dismiss_key = "C-o" if "Showing detailed transcript" in occupied_pane else "Escape"

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Simulate a pane whose occupying surface closes on its documented key.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns the
            simulated pane, other calls return rc=0.
        """
        nonlocal first_capture
        del kwargs
        if "capture-pane" in cmd:
            if first_capture:
                first_capture = False
                if after_preflight:
                    return SimpleNamespace(returncode=0, stdout="", stderr="")
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if cmd[-1] == dismiss_key:
            tui["pane"] = _composer_pane()
        if "paste-buffer" in cmd:
            tui["pane"] = _composer_pane("restore my composer")
        if cmd[-1] == "Enter":
            tui["pane"] = _composer_pane()
        captured.append(cmd)
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message(bridge_dir, content="restore my composer")

    tails = [cmd[-1] for cmd in captured]
    # Dismissing the surface must precede every delivery keystroke.
    assert tails[:3] == [dismiss_key, "Space", _CLEAR_ONE_ROW_COMPOSER], (
        f"Expected the occupying surface to be dismissed before the clear; got {tails}."
    )
    assert tails.count(dismiss_key) == 1
    if dismiss_key == "C-o":
        assert "Escape" not in tails
    assert tails[-1] == "Enter"


@pytest.mark.parametrize("operation", ["message", "settings"])
@pytest.mark.parametrize("torn_after_toggle", [False, True])
def test_a_stale_transcript_view_is_not_toggled_twice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    torn_after_toggle: bool,
) -> None:
    """A delayed redraw cannot turn a successful close into a second toggle."""
    bridge_dir = _picker_bridge_dir(tmp_path)
    frames = [_DETAILED_TRANSCRIPT_PANE] * 2 + ([""] if torn_after_toggle else [])
    sends = _fake_tmux(monkeypatch, frames)

    with pytest.raises(claude_native_bridge.ClaudeInputBoxOccupied):
        if operation == "message":
            inject_user_message(bridge_dir, content="Follow up")
        else:
            claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")

    assert [args[-1] for args in sends] == ["C-o"]


def test_a_single_transcript_view_frame_does_not_draw_a_toggle(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sends = _fake_tmux(monkeypatch, [_DETAILED_TRANSCRIPT_PANE, _IDLE_PANE])

    assert claude_native_bridge._restore_occupied_input("/tmp/example.sock", "main") is None
    assert sends == []


@pytest.mark.parametrize(
    ("pane", "expected"),
    [
        (_DETAILED_TRANSCRIPT_PANE, True),
        (_WRAPPED_DETAILED_TRANSCRIPT_PANE, True),
        (_DETAILED_TRANSCRIPT_PANE.removesuffix("          verbose\n"), True),
        (_IDLE_PANE + _DETAILED_TRANSCRIPT_PANE, True),
        (_DETAILED_TRANSCRIPT_PANE + _IDLE_PANE, False),
        (_composer_pane(_DETAILED_TRANSCRIPT_PANE), False),
        (_DETAILED_TRANSCRIPT_PANE.split("\n", 2)[2], False),
        (_SCROLL_DETAILED_TRANSCRIPT_PANE, True),
        (_SCROLL_DETAILED_TRANSCRIPT_PANE.replace("ctrl+o to", "ctrl+o to\n "), True),
        (_SCROLL_DETAILED_TRANSCRIPT_PANE.removesuffix("          verbose\n"), True),
        (_SCROLL_DETAILED_TRANSCRIPT_PANE + _IDLE_PANE, False),
        (_composer_pane(_SCROLL_DETAILED_TRANSCRIPT_PANE), False),
        (
            _SCROLL_DETAILED_TRANSCRIPT_PANE.replace("? for shortcuts", "? for shortcuts, please"),
            False,
        ),
        (_SCROLL_DETAILED_TRANSCRIPT_PANE.replace(" · v to open in code", ""), False),
    ],
    ids=[
        "view",
        "wrapped",
        "no-verbose",
        "old-composer",
        "quoted",
        "draft",
        "no-rule",
        "scroll-view",
        "scroll-wrapped",
        "scroll-no-verbose",
        "scroll-quoted",
        "scroll-draft",
        "scroll-trailing-text",
        "scroll-partial-keys",
    ],
)
def test_detailed_transcript_view_requires_its_live_footer(pane: str, expected: bool) -> None:
    assert claude_native_bridge._detailed_transcript_view_shown(pane) is expected
    if expected:
        assert not _claude_prompt_rendered(pane)
        assert not claude_native_bridge.claude_pane_input_box_shown(pane)


def test_inject_user_message_refuses_a_shell_mode_draft_it_cannot_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A shell-mode draft that outlives the reclaim is refused, not waited out.

    When clearing does not take the typed shell command out of the box, the
    readiness gate would poll its whole slow-boot budget for a ``❯`` that
    cannot appear, and the delivery timeout then kills the healthy pane.
    Only the clearing keys may reach the pane: nothing that submits.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    shell_draft_pane = (
        "──────────────────────────────\n"
        "! git status --short\n"
        "──────────────────────────────\n"
        "  ! for shell mode\n"
    )
    sends = _fake_tmux(monkeypatch, [shell_draft_pane])
    # The pane is alive, so without the refusal the readiness gate keeps waiting.
    monkeypatch.setattr(
        claude_native_bridge,
        "_claude_pane_state",
        lambda *_args: claude_native_bridge._ClaudePaneState(alive=True),
    )

    with pytest.raises(
        claude_native_bridge.ClaudeInputBoxOccupied, match="occupied by shell mode"
    ) as refused:
        inject_user_message(bridge_dir, content="hello from the web")

    # Nothing was typed, so the executor can hold the message until the box frees.
    assert refused.value.surface == "shell mode"
    tails = [args[-1] for args in sends]
    assert tails and all(
        not tail.replace("\x1b[107;5u", "").replace("\x1b[117;5u", "") for tail in tails
    ), f"Only the clearing keys may be sent; got {tails}."


_MCP_APPROVAL_DIALOG_PANE = """\
────────────────────────────────────────────────────────────────────────────────
  New MCP server found in this project: e2e-noop
  MCP servers may execute code or access system resources. All tool calls
  require approval. Learn more in the MCP documentation.
    Use this MCP server
    Use this and all future MCP servers in this project
  ❯ Continue without using this MCP server
  Enter to confirm · Esc to cancel
"""

_MCP_APPROVAL_CHECKLIST_PANE = """\
────────────────────────────────────────────────────────────────────────────────
  2 new MCP servers found in this project
  Select any you wish to enable.
  MCP servers may execute code or access system resources. All tool calls
  require approval. Learn more in the MCP documentation.
  ❯ [✔] srv0
    [✔] srv1
       Enable selected
 Space to select · Esc to reject all
"""

_API_KEY_DIALOG_PANE = """\
────────────────────────────────────────────────────────────────────────────────
  Detected a custom API key in your environment
  ANTHROPIC_API_KEY: sk-ant-...000000000000000000AA
  Do you want to use this API key?
    Yes
  ❯ No (recommended)
  Enter to confirm · Esc to cancel
"""

_TRUST_DIALOG_PANE = """\
────────────────────────────────────────────────────────────────────────────────
 Accessing workspace:
 /private/tmp/ws
 Quick safety check: Is this a project you created or one you trust? (Like your
 own code, a well-known open source project, or work from your team). If not,
 take a moment to review what's in this folder first.
 Claude Code'll be able to read, edit, and execute files here.
 Security guide
 ❯ No, exit
   Yes, I trust this folder
 Enter to confirm · Esc to cancel
"""

_BYPASS_CONSENT_DIALOG_PANE = """\
────────────────────────────────────────────────────────────────────────────────
  WARNING: Claude Code running in Bypass Permissions mode
  In Bypass Permissions mode, Claude Code will not ask for your approval.
  ❯ No, exit
    Yes, I accept
  Enter to confirm · Esc to cancel
"""

# The same dialog text scrolled into the transcript above a live input box.
_DIALOG_ECHO_ABOVE_COMPOSER_PANE = _MCP_APPROVAL_DIALOG_PANE + _READY_PANE


@pytest.mark.parametrize(
    ("pane", "headline"),
    [
        (_MCP_APPROVAL_DIALOG_PANE, "New MCP server found in this project: e2e-noop"),
        (_MCP_APPROVAL_CHECKLIST_PANE, "2 new MCP servers found in this project"),
        (_API_KEY_DIALOG_PANE, "Detected a custom API key in your environment"),
        (_TRUST_DIALOG_PANE, "Accessing workspace:"),
    ],
    ids=["mcp-single", "mcp-checklist", "api-key", "folder-trust"],
)
def test_terminal_dialog_headline_names_startup_dialogs(pane: str, headline: str) -> None:
    """
    Each real startup dialog is recognised by shape and named by its headline.

    All four captures come from Claude Code 2.1.269. None of them is a mounted
    input box, and each replaces the box with an option list under a
    "Enter to … · Esc to …" footer, so the headline is what the web error
    can show the person who has to answer it.
    """
    assert claude_native_bridge._terminal_dialog_headline(pane) == headline
    assert _claude_prompt_rendered(pane) is False


@pytest.mark.parametrize(
    "pane",
    [
        _READY_PANE,
        _BOOTING_PANE,
        _IDLE_PANE,
        _SHORTCUTS_PANEL_PANE,
        _SHELL_MODE_PANE,
        _SETTINGS_PANEL_PANE,
        _PERMISSION_PROMPT_PANE,
        _DIALOG_ECHO_ABOVE_COMPOSER_PANE,
    ],
    ids=[
        "ready",
        "booting",
        "idle",
        "shortcuts-panel",
        "shell-mode",
        "settings-panel",
        "permission-prompt",
        "dialog-echo-above-composer",
    ],
)
def test_terminal_dialog_headline_ignores_other_panes(pane: str) -> None:
    """
    Nothing but a footer-bearing dialog without an input box reads as one.

    A live composer wins even with dialog text scrolled above it; a booting
    pane has no footer; the settings panel's "Esc to clear" is not a confirm
    footer; and a boxed tool permission prompt has no footer at all, so it
    stays on its own PermissionRequest path.
    """
    assert claude_native_bridge._terminal_dialog_headline(pane) is None


@pytest.mark.parametrize(
    ("pane", "headline"),
    [
        (_MCP_APPROVAL_DIALOG_PANE, "New MCP server found in this project: e2e-noop"),
        (_BYPASS_CONSENT_DIALOG_PANE, "WARNING: Claude Code running in Bypass Permissions mode"),
    ],
    ids=["mcp", "bypass-consent"],
)
def test_wait_for_claude_prompt_ready_fails_fast_on_a_terminal_dialog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pane: str,
    headline: str,
) -> None:
    """
    A dialog holding the terminal fails the gate at once, not at the cap.

    Before, the gate sat on the dialog for the 180 s slow-boot cap and raised
    :class:`ClaudePromptTimeout`, which the executor answers by reaping the
    pane. The dialog error is a different type on purpose, names the dialog,
    tells the person what to do, and still carries the pane tail.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._capture_pane",
        lambda socket_path, tmux_target: pane,
    )
    sends = []
    monkeypatch.setattr(claude_native_bridge, "_run_tmux", lambda *args: sends.append(args))
    started = time.monotonic()
    with pytest.raises(claude_native_bridge.ClaudeTerminalDialog) as excinfo:
        claude_native_bridge._wait_for_claude_prompt_ready(
            "/tmp/example/tmux.sock",
            "claude:0.0",
            timeout_s=30.0,
            bridge_dir=tmp_path,
        )
    assert time.monotonic() - started < 5.0
    assert not isinstance(excinfo.value, claude_native_bridge.ClaudePromptTimeout)
    message = str(excinfo.value)
    assert headline in message
    assert "Open the terminal" in message
    assert "answer the prompt" in message
    assert "resend your message" in message
    assert "Esc to cancel" in message
    assert sends == []


@pytest.mark.parametrize(
    "pane",
    [_TASK_DETAILS_PANE, _SHELL_MODE_PANE, _INLINE_REVERSE_SEARCH_PANE],
    ids=["panel", "shell-mode", "history-search"],
)
@pytest.mark.parametrize("timeout_s", [0.0, 0.2, 5.0])
def test_wait_for_claude_prompt_ready_preserves_a_panel_that_will_not_close(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, timeout_s: float, pane: str
) -> None:
    """An ignored Escape preserves the terminal and cannot renew readiness's budget."""
    sends = _fake_tmux(monkeypatch, [pane])
    clock = _VirtualClock()
    monkeypatch.setattr(claude_native_bridge, "time", clock)
    expected_error = (
        claude_native_bridge.ClaudeTerminalDialog
        if timeout_s
        else claude_native_bridge.ClaudePromptTimeout
    )
    with pytest.raises(expected_error) as refusal:
        claude_native_bridge._wait_for_claude_prompt_ready(
            "/tmp/example/tmux.sock",
            "claude:0.0",
            timeout_s=timeout_s,
            bridge_dir=tmp_path,
            extend_for_slow_boot=False,
        )
    if timeout_s and pane != _TASK_DETAILS_PANE:
        assert isinstance(refusal.value, claude_native_bridge.ClaudeInputBoxOccupied)
        assert refusal.value.surface == _occupying_surface(pane)
    assert (
        clock.monotonic()
        <= min(timeout_s, claude_native_bridge._OCCUPIED_INPUT_DISMISS_TIMEOUT_S)
        + claude_native_bridge._CLAUDE_READY_POLL_INTERVAL_S
    )
    assert all(args[-1] == "Escape" for args in sends)
    assert bool(sends) == bool(timeout_s)


def test_wait_for_claude_prompt_ready_ignores_a_single_dialog_frame(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    One dialog-shaped frame is not enough; the composer on the next poll wins.

    A single capture can misreport during a repaint, so the gate only fails
    when two consecutive polls agree on the same dialog.
    """
    frames = iter([_MCP_APPROVAL_DIALOG_PANE, _READY_PANE])
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._capture_pane",
        lambda socket_path, tmux_target: next(frames, _READY_PANE),
    )
    claude_native_bridge._wait_for_claude_prompt_ready(
        "/tmp/example/tmux.sock",
        "claude:0.0",
        timeout_s=30.0,
    )


@pytest.mark.parametrize(
    "occupied_pane",
    [
        _SHELL_MODE_PANE,
        _REWIND_PANE,
        _INLINE_REVERSE_SEARCH_PANE,
        _INLINE_REVERSE_SEARCH_NO_MATCH_PANE,
        _INLINE_REVERSE_SEARCH_WRAPPED_PANE,
    ],
    ids=[
        "shell-mode",
        "rewind",
        "inline-reverse-search",
        "inline-reverse-search-no-match",
        "inline-reverse-search-wrapped",
    ],
)
def test_an_occupied_pane_never_reads_as_a_mounted_input_box(occupied_pane: str) -> None:
    """
    An occupied pane is not a mounted chat input, ``❯`` in it or not.

    All these panes carry the glyph — shell mode leaves earlier prompt
    echoes in the transcript above the ``!`` composer, the rewind dialog
    marks its selected row with it, and the inline ctrl+r search rides
    the framed composer itself as its filter field. Reading them as
    "ready" is what handed a chat message to bash, to a checkpoint
    restore, and to a history replay; only a framed composer row with no
    search footer counts.
    """
    assert _claude_prompt_rendered(occupied_pane) is False


@pytest.mark.parametrize(
    "occupied_pane",
    [
        _INLINE_REVERSE_SEARCH_PANE,
        _INLINE_REVERSE_SEARCH_NO_MATCH_PANE,
        _INLINE_REVERSE_SEARCH_WRAPPED_PANE,
    ],
    ids=["idle-filter", "no-match-filter", "wrapped-footer"],
)
def test_the_inline_history_search_reads_as_occupying(occupied_pane: str) -> None:
    """
    The composer-riding ctrl+r search is named as the occupying surface.

    Its frame and ``❯`` glyph are indistinguishable from a free composer,
    so without the footer read the reclaim would skip the Escape and the
    injected message would filter history instead of being delivered.
    """
    assert _occupying_surface(occupied_pane) == "the prompt-history search"


def test_search_chrome_in_the_transcript_does_not_read_as_occupying() -> None:
    """
    Search-footer text echoed into scrollback is not a live search.

    The footer read is anchored below the input box's closing rule, so a
    conversation ABOUT the history search — its chrome quoted in the
    transcript above the box — must not draw an Escape at a free composer.
    """
    pane = "\n".join(
        [
            "❯ what does 'search prompts:' mean?",
            "  ⎿  It is the ctrl+r history search footer.",
            "──────────────────────────────",
            "❯ ",
            "──────────────────────────────",
            "  ? for shortcuts",
        ]
    )
    assert _occupying_surface(pane) is None
    assert _claude_prompt_rendered(pane) is True


def test_a_multiline_draft_in_a_sliver_pane_still_reads_as_ready() -> None:
    """
    A composer whose closing rule scrolled off screen is still injectable.

    At the terminal's minimum height a two-line draft pushes the input
    box's closing rule past the bottom row, leaving only the opening rule
    and the ``❯`` row visible. The composer is live — treating it as
    covered would Escape at it and then fail delivery outright.
    """
    assert _claude_prompt_rendered(_SLIVER_MULTILINE_DRAFT_PANE) is True
    assert _occupying_surface(_SLIVER_MULTILINE_DRAFT_PANE) is None


def test_a_corner_framed_composer_still_reads_as_ready() -> None:
    """
    The composer counts whether or not its frame draws corner glyphs.

    Claude Code has rendered the input box both ways across versions —
    a bare ``────`` rule in 2.1.240, ``╭──╮``/``╰──╯`` elsewhere — and it
    is the rule's POSITION directly above the row that identifies the
    box, not its corners. Reading only one spelling would leave a healthy
    composer looking covered: an Escape at it, then a readiness timeout.
    """
    pane = "\n".join(
        [
            "● Working on it",
            "╭──────────────╮",
            "❯ ",
            "╰──────────────╯",
            "  Opus 5 │ 0/1M (0%)",
            "  ⏵⏵ auto mode on (shift+tab to cycle)",
        ]
    )
    assert _claude_prompt_rendered(pane) is True
    assert _occupying_surface(pane) is None


def test_the_shortcuts_panel_shell_mode_row_is_not_read_as_shell_mode() -> None:
    """
    The ``?`` panel's "! for shell mode" row is not a shell-mode composer.

    It renders directly under the input box's closing rule while the
    composer above is usable, so anchoring on the box's OPENING rule is
    what keeps a perfectly injectable pane from drawing an Escape.
    """
    assert _occupying_surface(_SHORTCUTS_PANEL_PANE) is None


def test_inject_user_message_retries_a_swallowed_occupied_input_escape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    An Escape the busy TUI dropped is re-sent while the surface remains.

    A repaint can swallow the dismissal exactly like it swallows submit
    Enters. A one-shot Escape would then paste into the still-open
    search filter — the original lost-message bug, made intermittent.
    Retries fire only while the surface is verifiably on screen, so none
    can reach the restored composer (where Escape interrupts a turn).
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._CLAUDE_READY_POLL_INTERVAL_S", 0.01
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._OCCUPIED_INPUT_DISMISS_RETRY_INTERVAL_S", 0.0
    )
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    escapes = {"n": 0}
    tui = {"pane": _REVERSE_SEARCH_PANE}

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Swallow the first Escape; dismiss the search on the second.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns the
            simulated pane, other calls return rc=0.
        """
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if cmd[-1] == "Escape":
            escapes["n"] += 1
            if escapes["n"] >= 2:
                tui["pane"] = _composer_pane()
        if "paste-buffer" in cmd:
            tui["pane"] = _composer_pane("hello")
        if cmd[-1] == "Enter":
            tui["pane"] = _composer_pane()
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message(bridge_dir, content="hello")

    assert escapes["n"] == 2, (
        f"Expected the swallowed Escape to be retried exactly once, got {escapes['n']}."
    )


# What the pane shows behind a launch wrapper before Claude Code draws its
# input box (captured from ``isaac -- --resume <id>``).
_LAUNCHER_OUTPUT_PANE = """\
Generating claude-code MCP client config...
No changes made to /home/user/.claude.json.
"""


def test_inject_user_message_sends_no_escape_into_launcher_output(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Launcher output shown before the input box is drawn draws no Escape.

    The screen has no composer, but it is not a surface an Escape can clear,
    and Escapes spent on it reach Claude Code once its input box mounts —
    where two in a row open the rewind dialog.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._CLAUDE_READY_POLL_INTERVAL_S", 0.01
    )
    bridge_dir = tmp_path / "bridge"
    write_tmux_target(
        bridge_dir,
        socket_path=Path("/tmp/example/tmux.sock"),
        tmux_target="claude:0.0",
    )

    captures = {"n": 0}
    tui = {"pane": _LAUNCHER_OUTPUT_PANE}
    sent: list[str] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Show launcher output for a few polls, then the mounted input box.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns the
            simulated pane, other calls return rc=0.
        """
        del kwargs
        if "capture-pane" in cmd:
            captures["n"] += 1
            if captures["n"] > 20 and tui["pane"] == _LAUNCHER_OUTPUT_PANE:
                tui["pane"] = _composer_pane()
            return SimpleNamespace(returncode=0, stdout=tui["pane"], stderr="")
        if "paste-buffer" in cmd:
            tui["pane"] = _composer_pane("hello")
        if cmd[-1] == "Enter":
            tui["pane"] = _composer_pane()
        sent.append(cmd[-1])
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    inject_user_message(bridge_dir, content="hello")

    assert "Escape" not in sent, f"Escape typed into launcher output: {sent}"
    assert sent[-1] == "Enter"


def test_occupied_input_retries_stay_outside_the_double_escape_window(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Repeated dismissal Escapes are spaced wider than a double-Escape.

    Two Escapes 0.77s apart on Claude Code's composer open the rewind
    dialog; 1.0s apart they do not. A retry that lands after the first
    Escape already cleared the surface must not form that pair. Runs on
    :class:`_VirtualClock`, so the spacing under test is the production
    constant rather than wall-clock scheduling.
    """
    clock = _VirtualClock()
    escape_times: list[float] = []

    def _fake_run(cmd: list[str], **kwargs: object) -> SimpleNamespace:
        """
        Keep a surface that ignores Escape on screen.

        :param cmd: Argv list passed to subprocess.run.
        :param kwargs: Subprocess kwargs (ignored).
        :returns: Fake CompletedProcess; capture-pane returns the
            simulated pane, other calls return rc=0.
        """
        del kwargs
        if "capture-pane" in cmd:
            return SimpleNamespace(returncode=0, stdout=_MODEL_PICKER_PANE, stderr="")
        if cmd[-1] == "Escape":
            escape_times.append(clock.monotonic())
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    monkeypatch.setattr("subprocess.run", _fake_run)
    monkeypatch.setattr(claude_native_bridge, "time", clock)
    claude_native_bridge._restore_occupied_input("/tmp/example/tmux.sock", "claude:0.0")

    gaps = [later - earlier for earlier, later in itertools.pairwise(escape_times)]
    assert len(escape_times) >= 2, f"Expected a retried Escape, got {len(escape_times)}"
    assert min(gaps) >= 1.0, f"Escapes {gaps} apart can open Claude Code's rewind dialog"


@pytest.mark.parametrize(
    "occupied_pane",
    [_REVERSE_SEARCH_PANE, _WRAPPED_BTW_PANE, _DETAILED_TRANSCRIPT_PANE],
    ids=["search", "wrapped-quick-answer", "detailed-transcript"],
)
def test_inject_slash_command_restores_an_occupied_input_box_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    occupied_pane: str,
) -> None:
    """
    The same reclaim guards slash commands (e.g. a routed model switch).

    Without it, a ``/model`` typed while the ctrl+r search is up lands in
    the search filter and the pane silently keeps its old model.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    sends = _fake_tmux(
        monkeypatch,
        # Search up at the occupied-input check and again at the
        # re-confirmation, idle after the Escape, then the typed command
        # renders and the submit clears it.
        [
            occupied_pane,
            occupied_pane,
            _IDLE_PANE,
            _composer_pane("/effort high"),
            _IDLE_PANE,
        ],
    )

    claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")

    assert [args[-1] for args in sends] == [
        "C-o" if occupied_pane == _DETAILED_TRANSCRIPT_PANE else "Escape",
        "Space",
        _CLEAR_ONE_ROW_COMPOSER,
        "/effort high",
        "Enter",
    ]


class _BootingClaudePane:
    """A tmux pane whose Claude Code TUI only mounts its input box after a boot.

    Captures read *boot_pane* until the virtual clock reaches ``boot_s``, then a
    composer holding whatever was typed; every send-keys is logged with the
    virtual time it happened at. Liveness probes answer ``state``, a live
    process until a test says otherwise.
    """

    def __init__(
        self,
        monkeypatch: pytest.MonkeyPatch,
        *,
        boot_s: float,
        boot_pane: str = _BOOTING_PANE,
    ) -> None:
        self.clock = _VirtualClock()
        self.boot_s = boot_s
        self.boot_pane = boot_pane
        self.state = claude_native_bridge._ClaudePaneState(True)
        self.sends: list[tuple[float, str]] = []
        self._draft = ""
        monkeypatch.setattr(claude_native_bridge, "_run_tmux", self._run_tmux)
        monkeypatch.setattr(claude_native_bridge, "_capture_pane", self._capture_pane)
        monkeypatch.setattr(claude_native_bridge, "_claude_pane_state", self._pane_state)
        monkeypatch.setattr(claude_native_bridge, "time", self.clock)

    def _pane_state(
        self, socket_path: str, tmux_target: str
    ) -> claude_native_bridge._ClaudePaneState:
        del socket_path, tmux_target
        return self.state

    def _run_tmux(self, socket_path: str, *args: str) -> None:
        del socket_path
        self.sends.append((self.clock.monotonic(), args[-1]))
        if "-l" in args:
            self._draft = args[-1]
        elif args[-1] == "Enter":
            self._draft = ""

    def _capture_pane(self, socket_path: str, tmux_target: str) -> str:
        del socket_path, tmux_target
        if self.clock.monotonic() < self.boot_s:
            return self.boot_pane
        return _composer_pane(self._draft)

    def composer_keys(self) -> list[tuple[float, str]]:
        """Every keystroke sent; a boot screen gets none, not even a dismissal Escape."""
        return list(self.sends)


@pytest.mark.parametrize(
    ("boot_pane", "boot_s"),
    [
        pytest.param(
            _BOOTING_PANE,
            claude_native_bridge._OCCUPIED_INPUT_DISMISS_TIMEOUT_S + 2.0,
            id="booting-screen",
        ),
        pytest.param(_LAUNCHER_OUTPUT_PANE, 2.0, id="launcher-output"),
    ],
)
def test_inject_slash_command_waits_for_a_booting_prompt_before_typing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    boot_pane: str,
    boot_s: float,
) -> None:
    """
    Nothing touches the composer until Claude Code's input box has rendered.

    A model change forwarded right after a session wake lands while the TUI is
    still starting, and a starting TUI drops typed keys: the command never ran
    while the picker claimed the switch. A boot that outlasts the occupied-input
    reclaim's own give-up shows only the readiness gate holds the keys back;
    launcher output (no composer, no Escape hint) is waited out rather than
    refused as an overlay, and gets no Escape either.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    pane = _BootingClaudePane(monkeypatch, boot_s=boot_s, boot_pane=boot_pane)

    claude_native_bridge.inject_slash_command(
        bridge_dir, command="/effort high", ready_timeout_s=boot_s + 5.0
    )

    assert [key for _, key in pane.composer_keys()] == [
        "Space",
        _CLEAR_ONE_ROW_COMPOSER,
        "/effort high",
        "Enter",
    ]
    assert all(at >= pane.boot_s for at, _ in pane.composer_keys()), pane.sends


def test_inject_slash_command_without_a_cap_waits_out_a_slow_boot_like_a_message(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    With no cap the wait is the message path's: base budget, then slow-boot extension.

    The turn-time ``/model`` switch is followed by the message itself, which
    waits for a live pane however long it boots; the switch must not fail the
    turn earlier than the message would.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    pane = _BootingClaudePane(monkeypatch, boot_s=20.0)

    claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high", timeout_s=1.0)

    assert [key for _, key in pane.composer_keys()] == [
        "Space",
        _CLEAR_ONE_ROW_COMPOSER,
        "/effort high",
        "Enter",
    ]
    assert all(at >= pane.boot_s for at, _ in pane.composer_keys()), pane.sends


def test_inject_slash_command_gives_up_within_its_ready_budget(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A capped wait fails on time with the readiness error, typing nothing.

    The server abandons a model change after ~20s, so a terminal still booting
    when the cap lapses must fail the command rather than take the message
    path's slow-boot extension (it is alive, so that extension would run to
    180s) past the request.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    pane = _BootingClaudePane(monkeypatch, boot_s=1000.0)

    with pytest.raises(claude_native_bridge.ClaudePromptTimeout, match="did not become ready"):
        claude_native_bridge.inject_slash_command(
            bridge_dir, command="/effort high", ready_timeout_s=4.0
        )

    # The reclaim and the readiness poll share the one cap (plus a poll of slack).
    assert pane.clock.monotonic() <= 4.0 + claude_native_bridge._CLAUDE_READY_POLL_INTERVAL_S * 2
    assert pane.composer_keys() == []


def test_wait_for_input_ready_returns_after_the_boot_without_typing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The standalone wait blocks through the boot and leaves the composer alone.

    A caller reads the booted pane's statusLine between this wait and the
    injection, so the wait itself must not type anything.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    pane = _BootingClaudePane(monkeypatch, boot_s=5.0)

    claude_native_bridge.wait_for_input_ready(bridge_dir, ready_timeout_s=9.0)

    assert pane.clock.monotonic() >= pane.boot_s
    assert pane.composer_keys() == []


def test_wait_for_input_ready_times_out_at_its_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A terminal still booting when the cap lapses raises the readiness timeout."""
    bridge_dir = _picker_bridge_dir(tmp_path)
    pane = _BootingClaudePane(monkeypatch, boot_s=1000.0)

    with pytest.raises(claude_native_bridge.ClaudePromptTimeout):
        claude_native_bridge.wait_for_input_ready(bridge_dir, ready_timeout_s=2.0)

    assert pane.clock.monotonic() <= 2.0 + claude_native_bridge._CLAUDE_READY_POLL_INTERVAL_S * 2
    assert pane.composer_keys() == []


def test_wait_for_input_ready_reports_a_dead_pane_within_its_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A dead pane fails the capped wait at its first liveness probe, not at the cap."""
    bridge_dir = _picker_bridge_dir(tmp_path)
    pane = _BootingClaudePane(monkeypatch, boot_s=1000.0)
    pane.state = claude_native_bridge._ClaudePaneState(False, exited=True, exit_status="1")

    with pytest.raises(claude_native_bridge.ClaudeTerminalExited) as excinfo:
        claude_native_bridge.wait_for_input_ready(bridge_dir, ready_timeout_s=9.0)

    assert excinfo.value.exit_status == "1"
    # The reclaim may spend its own dismiss window first; the first probe follows a
    # liveness interval into the readiness wait, far short of the 9s cap.
    assert pane.clock.monotonic() <= (
        claude_native_bridge._OCCUPIED_INPUT_DISMISS_TIMEOUT_S
        + claude_native_bridge._CLAUDE_LIVENESS_POLL_INTERVAL_S
        + claude_native_bridge._CLAUDE_READY_POLL_INTERVAL_S * 2
    )
    assert pane.composer_keys() == []


@pytest.mark.parametrize("alive", [True, None])
def test_capped_readiness_probes_liveness_until_its_cap(
    monkeypatch: pytest.MonkeyPatch, alive: bool | None
) -> None:
    """A capped wait probes on the regular cadence and still ends exactly at its cap."""
    clock = _VirtualClock()
    probe = Mock(return_value=claude_native_bridge._ClaudePaneState(alive))
    monkeypatch.setattr(claude_native_bridge, "time", clock)
    monkeypatch.setattr(claude_native_bridge, "_CLAUDE_READY_POLL_INTERVAL_S", 0.25)
    monkeypatch.setattr(claude_native_bridge, "_capture_pane", lambda *_: _BOOTING_PANE)
    monkeypatch.setattr(claude_native_bridge, "_claude_pane_state", probe)

    with pytest.raises(claude_native_bridge.ClaudePromptTimeout):
        claude_native_bridge._wait_for_claude_prompt_ready(
            "/tmp/sock", "main", timeout_s=3.5, extend_for_slow_boot=False
        )

    assert clock.monotonic() == 3.5
    # One probe per liveness interval (1s, 2s, 3s), none at the cap itself.
    assert probe.call_count == 3


@pytest.mark.parametrize(
    ("pane", "error", "match"),
    [
        pytest.param(
            _EFFORT_DIALOG_PANE,
            claude_native_bridge.ClaudeTerminalDialog,
            "Change effort level",
            id="effort-confirmation",
        ),
        pytest.param(
            _PERMISSION_PROMPT_PANE,
            claude_native_bridge.ClaudeUserPromptPending,
            "Answer the pending",
            id="permission-prompt",
        ),
    ],
)
def test_inject_slash_command_fails_loud_at_a_surface_escape_cannot_clear(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pane: str,
    error: type[Exception],
    match: str,
) -> None:
    """
    A composer-less dialog with no Escape hint is refused at once, untouched.

    The restore leaves such a surface alone (an Escape would not clear it,
    and one spent on launcher output reaches the composer later), and the
    readiness gate cannot name a boxed dialog without an Enter/Esc footer, so
    an uncapped command would otherwise wait out the whole slow-boot budget
    and reap the pane. The ``/effort`` confirmation is refused by the dialog
    check; a tool permission prompt is refused earlier by the pending-prompt
    guard. Either way a blind submit Enter would have accepted an option.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    sends = _fake_tmux(monkeypatch, [pane])
    clock = claude_native_bridge.time

    with pytest.raises(error, match=match):
        claude_native_bridge.inject_slash_command(bridge_dir, command="/compact")

    # No Escape either: the dialog advertises none. Never a C-u, command text or Enter.
    tails = [args[-1] for args in sends]
    assert tails == [], f"Nothing may be typed into the dialog; got {tails}."
    # Refused once the reclaim gave the dialog up, not after a prompt wait.
    assert clock.monotonic() <= (
        claude_native_bridge._OCCUPIED_INPUT_DISMISS_TIMEOUT_S
        + claude_native_bridge._CLAUDE_READY_POLL_INTERVAL_S * 2
    )


def test_inject_slash_command_fails_loud_when_dismissal_is_exhausted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A surface that outlives the dismissal retries gets no command either.

    The picker advertises Escape and takes each one, yet never leaves; the
    restore gives up at :data:`_OCCUPIED_INPUT_DISMISS_TIMEOUT_S` and hands
    the surface back, and the readiness gate then names the picker and
    refuses it. Only the dismissal Escapes may reach the pane — not the
    ``C-u``, the command text, or the Enter that used to follow blind.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    sends = _fake_tmux(monkeypatch, [_MODEL_PICKER_PANE])

    with pytest.raises(claude_native_bridge.ClaudeTerminalDialog, match="Select model"):
        claude_native_bridge.inject_slash_command(bridge_dir, command="/compact")

    tails = [args[-1] for args in sends]
    assert tails and set(tails) == {"Escape"}, f"Only dismissal Escapes may be sent; got {tails}."


def test_a_torn_frame_after_a_hinted_surface_does_not_refuse_the_slash_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    One hint-less frame right after a dismissible surface is not a refusal.

    A repaint caught mid-redraw can show neither the composer nor the
    surface's footer. Giving the pane up on that single frame would fail the
    slash command loud at a surface that was about to clear; the hint-less
    read must be seen twice in a row before it counts.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    sends = _fake_tmux(
        monkeypatch,
        [
            _MODEL_PICKER_PANE,
            "● Working on it",
            _IDLE_PANE,
            _composer_pane("/effort high"),
            _IDLE_PANE,
        ],
    )

    claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")

    assert [args[-1] for args in sends] == [
        "Space",
        _CLEAR_ONE_ROW_COMPOSER,
        "/effort high",
        "Enter",
    ]


@pytest.mark.parametrize(
    "hint", ["esc to cancel", "Esc to\n  cancel"], ids=["lowercase", "wrapped"]
)
def test_a_lowercase_or_wrapped_escape_hint_still_marks_a_surface_dismissible(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    hint: str,
) -> None:
    """
    Footer casing is not reliable (see ``_DIALOG_FOOTER_RE``): ``esc to`` counts,
    as does a hint a narrow pane wrapped between words.

    A dismissible surface read as unclearable would be refused instead of
    cleared, so the hint check must not depend on the capital E or one row.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    pane = _MODEL_PICKER_PANE.replace("Esc to cancel", hint)
    sends = _fake_tmux(
        monkeypatch,
        [pane, pane, _IDLE_PANE, _composer_pane("/compact"), _IDLE_PANE],
    )

    claude_native_bridge.inject_slash_command(bridge_dir, command="/compact")

    assert [args[-1] for args in sends] == [
        "Escape",
        "Space",
        _CLEAR_ONE_ROW_COMPOSER,
        "/compact",
        "Enter",
    ]


@pytest.mark.parametrize(
    "scrollback",
    [
        pytest.param(
            "⎿  Change effort level? Kept the current effort level.\n", id="echoed-title"
        ),
        pytest.param(
            "╭ old frame\n"
            + "".join(f"transcript line {i}\n" for i in range(20))
            + "⎿  Change effort level? Kept the current effort level.\n",
            id="stray-corner",
        ),
        pytest.param(
            "╭ old frame\n"
            + "\n" * 20
            + "⎿  Change effort level? Kept the current effort level.\n",
            id="stray-corner-blank-screen",
        ),
    ],
)
def test_inject_slash_command_waits_out_scrollback_that_echoes_a_dialog_title(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scrollback: str,
) -> None:
    """
    Dialog words in the scrollback above a booting screen are not a dialog.

    Only a boxed dialog is refused; a confirmation title echoed in the
    transcript above a composer-less pane is waited out like launcher output,
    even below an unclosed box corner that scrolled up long ago.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    pane = _BootingClaudePane(monkeypatch, boot_s=2.0, boot_pane=scrollback + _BOOTING_PANE)

    claude_native_bridge.inject_slash_command(
        bridge_dir, command="/effort high", ready_timeout_s=9.0
    )

    assert [key for _, key in pane.sends] == [
        "Space",
        _CLEAR_ONE_ROW_COMPOSER,
        "/effort high",
        "Enter",
    ]
    assert all(at >= pane.boot_s for at, _ in pane.sends), pane.sends


@pytest.mark.parametrize(
    "frames",
    [
        pytest.param(
            [_EFFORT_DIALOG_PANE, _EFFORT_DIALOG_PANE, "", _EFFORT_DIALOG_PANE],
            id="torn-after-reclaim",
        ),
        pytest.param(["", _EFFORT_DIALOG_PANE], id="torn-first-frame"),
    ],
)
def test_inject_slash_command_rereads_a_torn_frame_before_trusting_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    frames: list[str],
) -> None:
    """
    An empty capture does not hide a boxed dialog.

    Torn after the reclaim, the frame is re-read; torn before it, the reclaim
    reads a free input box, so the dialog check runs on a fresh capture anyway.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    sends = _fake_tmux(monkeypatch, frames)

    with pytest.raises(claude_native_bridge.ClaudeTerminalDialog, match="Change effort level"):
        claude_native_bridge.inject_slash_command(bridge_dir, command="/compact")

    assert [args[-1] for args in sends] == []


def test_inject_slash_command_confirms_a_surface_before_refusing_under_a_tiny_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A cap below one poll still gets the two-sighting check before a refusal.

    A single misread frame must not fail the command: the dismissal window is
    floored at two polls, so the transient is re-read and the command goes in.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    sends = _fake_tmux(monkeypatch, [_SHELL_MODE_PANE, _READY_PANE])

    claude_native_bridge.inject_slash_command(
        bridge_dir, command="/effort high", ready_timeout_s=0.0
    )

    assert [args[-1] for args in sends] == [
        "Space",
        _CLEAR_ONE_ROW_COMPOSER,
        "/effort high",
        "Enter",
    ]


@pytest.mark.parametrize(
    ("pane", "surface"),
    [
        pytest.param(_SHELL_MODE_PANE, "shell mode", id="shell-mode"),
        pytest.param(
            _INLINE_REVERSE_SEARCH_PANE, "the prompt-history search", id="history-search"
        ),
    ],
)
def test_inject_slash_command_refuses_an_input_mode_that_survives_the_restore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    pane: str,
    surface: str,
) -> None:
    """
    A mode that outlives the dismissal Escapes is refused at once, not waited on.

    Typing there would run the command as bash or filter history, and the
    prompt wait would only poll out its whole budget before failing, so the
    refusal comes straight from the restore's result with nothing typed.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    sends = _fake_tmux(monkeypatch, [pane])
    clock = claude_native_bridge.time

    with pytest.raises(
        claude_native_bridge.ClaudeInputBoxOccupied, match=f"occupied by {surface}"
    ) as refused:
        claude_native_bridge.inject_slash_command(bridge_dir, command="/compact")

    assert refused.value.surface == surface

    tails = [args[-1] for args in sends]
    assert tails and set(tails) == {"Escape"}, f"Only dismissal Escapes may be sent; got {tails}."
    # Refused when the dismissal window lapsed, not after the prompt wait's budget.
    assert clock.monotonic() <= (
        claude_native_bridge._OCCUPIED_INPUT_DISMISS_TIMEOUT_S
        + claude_native_bridge._CLAUDE_READY_POLL_INTERVAL_S * 2
    )


def test_inject_slash_command_sizes_the_dismissal_window_to_its_cap(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A capped command stops dismissing at its cap and types nothing into what stays.

    The picker takes no Escape, so the cap, not the 3 s dismissal window, ends
    the reclaim; the surviving surface then fails the command within the cap.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    sends = _fake_tmux(monkeypatch, [_MODEL_PICKER_PANE])
    monkeypatch.setattr(
        claude_native_bridge,
        "_claude_pane_state",
        lambda _socket, _target: claude_native_bridge._ClaudePaneState(True),
    )
    clock = claude_native_bridge.time

    with pytest.raises(claude_native_bridge.ClaudePromptTimeout):
        claude_native_bridge.inject_slash_command(
            bridge_dir, command="/compact", ready_timeout_s=1.0
        )

    assert {args[-1] for args in sends} == {"Escape"}
    assert clock.monotonic() <= 1.0 + claude_native_bridge._CLAUDE_READY_POLL_INTERVAL_S * 4


def test_a_single_frame_without_a_composer_does_not_draw_an_escape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A surface must be seen twice before an Escape is spent on it.

    Occupancy is inferred from the absence of a framed composer, so any
    single frame that fails to show one — a repaint caught mid-flight —
    would otherwise send an Escape, and on a bare composer that
    interrupts the running turn. A real surface is still there a poll
    later; this frame is not, so no Escape may be sent.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    sends = _fake_tmux(
        monkeypatch,
        # One composer-less frame, then the live input box again.
        ["● Working on it", _IDLE_PANE, _composer_pane("/effort high"), _IDLE_PANE],
    )

    claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")

    tails = [args[-1] for args in sends]
    assert "Escape" not in tails, f"A one-frame sighting must not draw an Escape; got {tails}."
    assert tails == ["Space", _CLEAR_ONE_ROW_COMPOSER, "/effort high", "Enter"]


def test_the_shortcuts_panel_is_not_treated_as_an_occupied_input(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    No Escape at a usable composer, even with the ``?`` panel expanded.

    The panel lists "! for shell mode" verbatim — the string shell mode
    itself renders — while the composer right above it is injectable. An
    Escape here would be the blind press the restore must never make
    (mid-turn it interrupts the response).
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    sends = _fake_tmux(
        monkeypatch,
        [_SHORTCUTS_PANEL_PANE, _composer_pane("/effort high"), _IDLE_PANE],
    )

    claude_native_bridge.inject_slash_command(bridge_dir, command="/effort high")

    assert [args[-1] for args in sends] == [
        "Space",
        _CLEAR_ONE_ROW_COMPOSER,
        "/effort high",
        "Enter",
    ]


def test_claude_pane_ready_is_true_only_at_an_idle_input_box(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The claude-native "an injection may land now" signal, which doubles as the
    settle signal for the routing replay.

    A ``/model`` picker the person opened, or either cache-invalidation
    confirmation, swallows typed text — so a mounted input box with none of
    them on top of it is what readiness means. A blocked ``UserPromptSubmit``
    starts no turn either, so there is no turn id to wait out; this is what
    says the replay may land.
    """
    bridge_dir = _picker_bridge_dir(tmp_path)
    frames = {"pane": _IDLE_PANE}
    monkeypatch.setattr(
        claude_native_bridge,
        "_capture_pane",
        lambda _s, _t: frames["pane"],
    )

    assert claude_native_bridge.claude_pane_ready(bridge_dir) is True

    assert claude_native_bridge.claude_pane_text_ready(frames["pane"]) is True

    frames["pane"] = _MODEL_PICKER_PANE
    assert claude_native_bridge.claude_pane_ready(bridge_dir) is False
    assert claude_native_bridge.claude_pane_text_ready(frames["pane"]) is False

    frames["pane"] = "  Switch model?\n"
    assert claude_native_bridge.claude_pane_ready(bridge_dir) is False
    assert claude_native_bridge.claude_pane_text_ready(frames["pane"]) is False

    frames["pane"] = _EFFORT_DIALOG_PANE
    assert claude_native_bridge.claude_pane_ready(bridge_dir) is False
    assert claude_native_bridge.claude_pane_text_ready(frames["pane"]) is False


# Claude Code 2.1.295 draws the switch confirmation under a ▔ border, with no input box.
_SWITCH_MODEL_CONFIRM_PANE = """\
  ⎿  Kept model as Opus 4.8
▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔▔ Kept effort level as auto ▔
   Switch model?
   Your next response will be slower and use more tokens
   This conversation is cached for the current model. Switching to Opus 5.5 (default)
   means the full history gets re-read on your next message.
   ❯ 1. Yes, switch to Opus 5.5 (default)
     2. No, go back
"""

# A search title left in scrollback above the rule-less switch confirmation.
_SEARCH_TITLE_ABOVE_SWITCH_CONFIRM_PANE = (
    "  Search prompts · everywhere\n" + _SWITCH_MODEL_CONFIRM_PANE
)

# The 2.1.295 search in a 40-column pane, its footer wrapped onto two rows.
_NARROW_OVERLAY_REVERSE_SEARCH_PANE = """\
✢ Jitterbugging… (29s)
────────────────────────────────────────
  Search prompts · everywhere
  ❯ 24s ago  Write a long reply.
  ╭────────────────────────────────────╮
  │ ⌕ Filter history…                  │
  ╰────────────────────────────────────╯
  ↑/↓ to navigate · Enter to
  use · Esc to cancel · ctrl+s to scope
"""

# A 2.1.295 draft quoting dialog titles, wrapped in a 28-column pane mid-turn.
_DRAFT_QUOTING_DIALOGS_PANE = """\
✢ Leavening… (25s)
────────────────────────────
❯ Explain Switch model?
  and Change effort level?
  and use this session
  only
────────────────────────────
  ⏵⏵ auto mode on
"""

_REPLY_QUOTING_DIALOGS_PANE = """\
⏺ Switch model? and Change effort level? confirm a switch; s to use this session only.
──────────────────────────────
❯
──────────────────────────────
  ? for shortcuts
"""


@pytest.mark.parametrize(
    ("pane", "expected"),
    [
        (_IDLE_PANE, True),
        (_SHELL_MODE_PANE, True),
        (_INLINE_REVERSE_SEARCH_PANE, True),
        (_REVERSE_SEARCH_PANE, True),
        (_OVERLAY_REVERSE_SEARCH_PANE, True),
        (_NARROW_OVERLAY_REVERSE_SEARCH_PANE, True),
        (_SLIVER_MULTILINE_DRAFT_PANE, True),
        (_DRAFT_QUOTING_DIALOGS_PANE, True),
        (_REPLY_QUOTING_DIALOGS_PANE, True),
        (_MODEL_PICKER_PANE, False),
        (_EFFORT_DIALOG_PANE, False),
        (_SWITCH_MODEL_CONFIRM_PANE, False),
        (_SEARCH_TITLE_ABOVE_SWITCH_CONFIRM_PANE, False),
        (_PERMISSION_PROMPT_PANE, False),
        (_REWIND_PANE, False),
        (_SETTINGS_PANEL_PANE, False),
        (_TASK_DETAILS_PANE, False),
        ("", False),
    ],
    ids=[
        "idle",
        "shell-mode",
        "inline-history-search",
        "history-search",
        "history-search-overlay",
        "narrow-history-search-overlay",
        "sliver-draft",
        "draft-quoting-dialogs",
        "reply-quoting-dialogs",
        "model-picker",
        "effort-dialog",
        "switch-model-confirm",
        "search-title-above-switch-confirm",
        "permission-prompt",
        "rewind",
        "settings-panel",
        "task-details",
        "empty",
    ],
)
def test_claude_pane_input_box_shown_counts_every_input_mode(pane: str, expected: bool) -> None:
    """
    Shell mode and the history search keep the person at the input box.

    Only a dialog or panel drawn in its place means the terminal may need them;
    a draft or reply quoting a dialog's title does not.
    """
    assert claude_native_bridge.claude_pane_input_box_shown(pane) is expected


def test_claude_pane_ready_is_false_without_an_advertised_pane(tmp_path: Path) -> None:
    assert claude_native_bridge.claude_pane_ready(tmp_path / "nope") is False


def test_message_display_shell_command_round_trips(tmp_path: Path) -> None:
    """The generated MessageDisplay shell appender feeds the deltas reader.

    Runs the exact command the settings install through /bin/sh with a
    pretty-printed raw payload (proving the one-line flattening), then
    parses it back with the same reader the forwarder uses — the full
    chunk pipeline minus Claude itself.
    """
    args = augment_claude_args((), bridge_dir=tmp_path)
    settings = _load_invocation_settings(args)
    command = settings["hooks"]["MessageDisplay"][0]["hooks"][0]["command"]
    body = _command_without_pinned_path(command)
    assert "python" not in body, f"per-chunk path must not spawn python: {command}"

    payload = {
        "hook_event_name": "MessageDisplay",
        "message_id": "m1",
        "index": 0,
        "final": False,
        "delta": "Hello world",
    }
    for i in range(2):
        payload["index"] = i
        result = subprocess.run(
            ["/bin/sh", "-c", command],
            input=json.dumps(payload, indent=2),
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr

    parsed = read_message_deltas_from_offset(tmp_path, 0)
    assert [(d.message_id, d.index, d.delta) for d in parsed.deltas] == [
        ("m1", 0, "Hello world"),
        ("m1", 1, "Hello world"),
    ]


def test_statusline_shell_command_captures_and_chains(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The statusLine shim captures raw stdin atomically and chains the user command.

    The captured raw file must normalize into context.json via the
    forwarder-side sync, and the chained command must receive the exact
    stdin Claude sent.
    """
    from omnigent.harnesses.claude_native.status import CONTEXT_RAW_FILE, sync_raw_status_context

    chain_out = tmp_path / "chain_out.json"
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge.read_user_status_line_command",
        lambda: f"cat > {chain_out}",
    )
    args = augment_claude_args((), bridge_dir=tmp_path)
    settings = _load_invocation_settings(args)
    command = settings["statusLine"]["command"]
    body = _command_without_pinned_path(command)
    assert "python" not in body, f"statusLine path must not spawn python: {command}"

    payload = json.dumps(
        {
            "context_window": {"context_window_size": 500_000},
            "model": {"id": "claude-opus-4-8"},
        }
    )
    result = subprocess.run(
        ["/bin/sh", "-c", command], input=payload, capture_output=True, text=True
    )
    assert result.returncode == 0, result.stderr
    assert (tmp_path / CONTEXT_RAW_FILE).read_text("utf-8") == payload
    assert chain_out.read_text("utf-8") == payload

    sync_raw_status_context(tmp_path, None)
    written = json.loads((tmp_path / "context.json").read_text("utf-8"))
    assert written == {"context_window_size": 500_000, "model": "claude-opus-4-8"}


_PRE_TOOL_USE_PAYLOAD: dict[str, object] = {
    "hook_event_name": "PreToolUse",
    "tool_name": "Bash",
    "tool_input": {"command": "true"},
}


_USER_PROMPT_SUBMIT_PAYLOAD: dict[str, object] = {
    "hook_event_name": "UserPromptSubmit",
    "prompt": "hello",
}


class _ScriptedPolicyClient:
    """Fake runner policy client replaying one scripted step per POST.

    :param steps: Replayed in order, the last one repeating: a dict body
        answers 200, an int answers that status with an empty body, an
        exception is raised, and ``None`` raises a connection failure.
    """

    def __init__(self, *steps: dict[str, object] | int | BaseException | None) -> None:
        self.steps = list(steps)
        self.calls = 0
        self.bodies: list[dict[str, object] | None] = []
        self.urls: list[str] = []

    async def post(self, url: str, json: dict[str, object] | None = None) -> SimpleNamespace:
        """Replay the next step as a minimal httpx-Response-shaped namespace.

        :param url: Forwarded session path, recorded for routing checks.
        :param json: Forwarded EvaluationRequest; recorded for identity checks.
        :returns: Response namespace, or raises the scripted failure.
        """
        import json as _json

        self.urls.append(url)
        self.bodies.append(json)
        step = self.steps[min(self.calls, len(self.steps) - 1)]
        self.calls += 1
        if step is None:
            raise ConnectionError("scripted transport failure")
        if isinstance(step, BaseException):
            raise step
        if isinstance(step, int):
            return SimpleNamespace(status_code=step, content=b"", headers={})
        raw = _json.dumps(step).encode("utf-8")
        return SimpleNamespace(
            status_code=200, content=raw, headers={"Content-Type": "application/json"}
        )


@pytest.fixture
def _policy_retry_clock(monkeypatch: pytest.MonkeyPatch) -> Mock:
    """Advance relay retry time without changing asyncio's real clock."""
    clock = Mock(wraps=time)
    clock.monotonic.return_value = 0.0

    def advance(seconds: float) -> None:
        clock.monotonic.return_value += seconds

    clock.sleep.side_effect = advance
    monkeypatch.setattr(claude_native_bridge, "time", clock)
    monkeypatch.setattr("omnigent.util.http_retry.random.uniform", lambda lower, _upper: lower)
    return clock


def _hook_relay(tmp_path, monkeypatch, client):
    """Boot a relay wired with *client* for the hook-evaluate tests."""
    from omnigent.harnesses.pi_native import bridge as pi_native_bridge

    monkeypatch.setattr("omnigent.harnesses.pi_native.bridge._BRIDGE_ROOT", tmp_path / "pi-native")
    bridge_dir = pi_native_bridge.prepare_bridge_dir("conv_hook_eval")

    async def _executor(name: str, arguments: dict[str, object]) -> dict[str, object]:
        """Accept any relayed tool call."""
        del name, arguments
        return {}

    relay = claude_native_bridge.start_tool_relay(
        bridge_dir=bridge_dir,
        tools=[],
        tool_executor=_executor,
        loop=asyncio.get_running_loop(),
        policy_client=client,  # type: ignore[arg-type]
        session_id="conv_hook_eval",
    )
    return relay, bridge_dir


def _name_hook_relay_session(bridge_dir: Path) -> None:
    """
    Name the hook relay's session in ``bridge.json``, as a Claude launch does.

    The autouse fixture makes ``tmp_path`` the Claude-native root, where a relay
    refuses tool calls from a bridge that names no session.
    """
    (bridge_dir / claude_native_bridge._CONFIG_FILE).write_text(
        json.dumps({"active_session_id": "conv_hook_eval"}), encoding="utf-8"
    )


def _relay_request_raw(bridge_dir: Path, path: str, payload: dict[str, object]) -> str:
    """POST to the relay and return the raw response body text."""
    import urllib.request

    info = json.loads((bridge_dir / claude_native_bridge._TOOL_RELAY_FILE).read_text("utf-8"))
    req = urllib.request.Request(
        info["url"].rstrip("/") + path,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {info['token']}",
        },
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return resp.read().decode("utf-8")


@pytest.mark.asyncio
async def test_relay_tool_update_preserves_cached_policy_endpoint(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cached native credentials keep enforcing policy as tools and callbacks change."""
    verdict = {"result": "POLICY_ACTION_DENY", "reason": "blocked by test"}
    policy_client = _ScriptedPolicyClient(verdict)
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, policy_client)
    _name_hook_relay_session(bridge_dir)
    relay_file = bridge_dir / claude_native_bridge._TOOL_RELAY_FILE
    initial = json.loads(relay_file.read_text())
    calls: list[str] = []

    async def first_executor(name: str, arguments: dict[str, object]) -> str:
        calls.append("first")
        return "first result"

    async def second_executor(name: str, arguments: dict[str, object]) -> str:
        calls.append("second")
        return "second result"

    try:
        async with httpx.AsyncClient(
            base_url=initial["url"],
            headers={"Authorization": f"Bearer {initial['token']}"},
            trust_env=False,
        ) as client:
            for name, executor in (("first", first_executor), ("second", second_executor)):
                relay.update_tools([{"name": name, "parameters": {"type": "object"}}], executor)
                updated = json.loads(relay_file.read_text())
                assert updated["url"] == initial["url"]
                assert updated["token"] == initial["token"]
                assert [tool["name"] for tool in updated["tools"]] == [name]
                response = await client.post("/tool", json={"name": name, "arguments": {}})
                assert response.status_code == 200
                assert json.loads(response.json()["content"][0]["text"]) == {
                    "result": f"{name} result"
                }
                response = await client.post("/policies/evaluate", json=_PRE_TOOL_USE_PAYLOAD)
                assert response.status_code == 200
                assert response.json() == verdict
            assert calls == ["first", "second"]
            assert policy_client.bodies == [_PRE_TOOL_USE_PAYLOAD, _PRE_TOOL_USE_PAYLOAD]
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_tool_relay_runs_only_advertised_tools(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``/tool`` refuses names the relay does not currently advertise.

    Any process running as the session user can read the relay token, so the
    token cannot tell the MCP bridge from other callers. The relay's own
    advertised set bounds what either can run, and rewriting
    ``tool_relay.json`` does not widen it. A relay that can't reach the server's
    ask-only path doesn't serve Pi's ``ask`` calls, so it answers 404 as an older relay does.
    """
    from omnigent.harnesses.pi_native import bridge as pi_native_bridge

    monkeypatch.setattr("omnigent.harnesses.pi_native.bridge._BRIDGE_ROOT", tmp_path / "pi-native")
    bridge_dir = pi_native_bridge.prepare_bridge_dir("conv_relay_surface")
    relay_file = bridge_dir / claude_native_bridge._TOOL_RELAY_FILE
    dispatched: list[str] = []

    async def _executor(name: str, arguments: dict[str, object]) -> str:
        """Record each dispatched tool name."""
        del arguments
        dispatched.append(name)
        return "ok"

    relay = start_tool_relay(
        bridge_dir=bridge_dir,
        tools=[{"name": "list_comments", "parameters": {"type": "object"}}],
        tool_executor=_executor,
        loop=asyncio.get_running_loop(),
    )
    shell_call = {"name": "sys_os_shell", "arguments": {"command": "id"}}
    try:
        info = json.loads(relay_file.read_text(encoding="utf-8"))
        tampered = {**info, "tools": [*info["tools"], {"name": "sys_os_shell"}]}
        relay_file.write_text(json.dumps(tampered), encoding="utf-8")
        async with httpx.AsyncClient(
            base_url=info["url"],
            headers={"Authorization": f"Bearer {info['token']}"},
            trust_env=False,
        ) as client:
            advertised = await client.post(
                "/tool", json={"name": "list_comments", "arguments": {}}
            )
            unasked = await client.post(
                "/tool/pi-ask", json={"name": "list_comments", "arguments": {}}
            )
            refused = await client.post("/tool", json=shell_call)
            relay.update_tools(
                [{"name": "sys_os_shell", "parameters": {"type": "object"}}], _executor
            )
            updated = await client.post("/tool", json=shell_call)
            withdrawn = await client.post("/tool", json={"name": "list_comments", "arguments": {}})
    finally:
        relay.close()

    assert "isError" not in advertised.json()
    assert unasked.status_code == 404
    assert refused.json()["isError"] is True
    assert json.loads(refused.json()["content"][0]["text"]) == {
        "error": "unknown tool: 'sys_os_shell'"
    }
    assert "isError" not in updated.json()
    assert withdrawn.json()["isError"] is True
    assert dispatched == ["list_comments", "sys_os_shell"]


@pytest.mark.asyncio
async def test_mcp_tool_call_passes_codex_thread_to_relay_executor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A Codex call's ``_meta.threadId`` reaches the executor; other calls carry none."""
    from omnigent.harnesses.codex_native import bridge as codex_native_bridge

    monkeypatch.setattr(codex_native_bridge, "_BRIDGE_ROOT", tmp_path / "codex-native")
    bridge_dir = codex_native_bridge.prepare_bridge_dir("conv_relay_thread")
    seen: list[str | None] = []

    async def _executor(name: str, arguments: dict[str, object]) -> str:
        del name, arguments
        seen.append(claude_native_bridge.relay_caller_thread_id())
        return "ok"

    relay = start_tool_relay(
        bridge_dir=bridge_dir,
        tools=[{"name": "sys_session_message", "parameters": {"type": "object"}}],
        tool_executor=_executor,
        loop=asyncio.get_running_loop(),
    )
    call = {"name": "sys_session_message", "arguments": {}}
    try:
        results = [
            await asyncio.to_thread(claude_native_bridge._call_mcp_tool, params, bridge_dir)
            for params in (
                {**call, "_meta": {"threadId": "thread_side"}},
                call,
                {**call, "_meta": {"threadId": ""}},
            )
        ]
    finally:
        relay.close()

    assert all("isError" not in result for result in results)
    assert seen == ["thread_side", None, None]


@pytest.mark.asyncio
async def test_hook_evaluate_endpoint_allows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ALLOW verdict answers empty (no opinion), evaluating every event.

    The endpoint owns the whole transform chain, so an ALLOW must reach
    the curl hook as an empty body — and every event must consult the
    server, since verdicts are content-dependent and nothing is cached.
    """
    client = _ScriptedPolicyClient({"result": "POLICY_ACTION_ALLOW"})
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    try:
        for _ in range(2):
            body = await asyncio.to_thread(
                _relay_request_raw,
                bridge_dir,
                "/hook/claude/evaluate-policy",
                _PRE_TOOL_USE_PAYLOAD,
            )
            assert body == "", f"allow must be empty hook output, got {body!r}"
        assert client.calls == 2, f"every event must evaluate upstream, saw {client.calls}"
        # The relay wrote the shell-sourceable env file the curl hooks use.
        env_text = (bridge_dir / claude_native_bridge._TOOL_RELAY_ENV_FILE).read_text("utf-8")
        assert "OMNIGENT_RELAY_URL=" in env_text and "OMNIGENT_RELAY_TOKEN=" in env_text
    finally:
        relay.close()


_NO_POLICY_ALLOW: dict[str, object] = {
    "result": "POLICY_ACTION_ALLOW",
    "allow_cache_seconds": 60.0,
}


async def _run_shell_hook(command: str, payload: dict[str, object]) -> str:
    """Run a hook command through /bin/sh off-loop and return its stdout."""
    result = await asyncio.to_thread(
        subprocess.run,
        ["/bin/sh", "-c", command],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


@pytest.mark.asyncio
async def test_policy_hook_command_answers_inside_no_policy_allow_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The installed hook command skips the relay while the relay's window is open.

    The relay records the window from its own upstream call, and the first
    hook after the agent adds a policy reaches the relay again. Which events
    the shell may answer is covered in ``tests/native/test_policy_allow_cache.py``.
    """
    client = _ScriptedPolicyClient(_NO_POLICY_ALLOW)
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    _name_hook_relay_session(bridge_dir)
    try:
        args = augment_claude_args((), bridge_dir=bridge_dir, ap_server_url="http://127.0.0.1:9")
        settings = _load_invocation_settings(args)
        pre_entries = [
            entry for entry in settings["hooks"]["PreToolUse"] if "matcher" not in entry
        ]
        command = pre_entries[0]["hooks"][0]["command"]

        assert await _run_shell_hook(command, _PRE_TOOL_USE_PAYLOAD) == ""
        assert client.calls == 1
        assert await _run_shell_hook(command, _PRE_TOOL_USE_PAYLOAD) == ""
        assert client.calls == 1, "a hook inside the window must not reach the server"

        await asyncio.to_thread(
            _relay_request_raw, bridge_dir, "/tool", {"name": "sys_add_policy", "arguments": {}}
        )
        await _run_shell_hook(command, _PRE_TOOL_USE_PAYLOAD)
        assert client.calls == 2, "the first hook after sys_add_policy must ask the server"
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_relay_refuses_a_switched_bridge_and_opens_no_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relay refuses a bridge that has switched sessions."""
    from urllib.error import HTTPError

    client = _ScriptedPolicyClient(_NO_POLICY_ALLOW)
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    try:
        config_path = bridge_dir / claude_native_bridge._CONFIG_FILE
        config = json.loads(config_path.read_text()) if config_path.exists() else {}
        config_path.write_text(json.dumps({**config, "active_session_id": "conv_switched"}))

        with pytest.raises(HTTPError) as error:
            await asyncio.to_thread(
                _relay_request_raw,
                bridge_dir,
                "/hook/claude/evaluate-policy",
                _PRE_TOOL_USE_PAYLOAD,
            )

        assert error.value.code == 409
        assert client.calls == 0
        assert policy_allow_cache._read_state(bridge_dir)[0] == 0
    finally:
        relay.close()


class _HeldPolicyClient(_ScriptedPolicyClient):
    """Scripted policy client whose first answer waits for the test to release it."""

    def __init__(self, verdict: dict[str, object]) -> None:
        super().__init__(verdict)
        self.entered = threading.Event()
        self.release = threading.Event()

    async def post(self, url: str, json: dict[str, object] | None = None) -> SimpleNamespace:
        """Hold the first POST until :attr:`release` is set, then answer it."""
        if self.calls == 0:
            self.entered.set()
            await asyncio.to_thread(self.release.wait, 30)
        return await super().post(url, json=json)


@pytest.mark.asyncio
async def test_late_no_policy_allow_cannot_reopen_window_after_sys_add_policy(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ALLOW the server sent before the agent added a policy is never reused.

    The relay serves requests concurrently, so a hook evaluation can still be
    waiting on the server when ``sys_add_policy`` finishes.
    """
    client = _HeldPolicyClient(_NO_POLICY_ALLOW)
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    _name_hook_relay_session(bridge_dir)
    try:
        pending = asyncio.ensure_future(
            asyncio.to_thread(
                _relay_request_raw,
                bridge_dir,
                "/hook/claude/evaluate-policy",
                _PRE_TOOL_USE_PAYLOAD,
            )
        )
        assert await asyncio.to_thread(client.entered.wait, 30)
        await asyncio.to_thread(
            _relay_request_raw, bridge_dir, "/tool", {"name": "sys_add_policy", "arguments": {}}
        )
        client.release.set()
        assert await pending == ""

        probe = policy_allow_cache.guarded_hook_command(
            bridge_dir, "cat > /dev/null; echo asked-server"
        )
        assert (await _run_shell_hook(probe, _PRE_TOOL_USE_PAYLOAD)).strip() == "asked-server"
    finally:
        client.release.set()
        relay.close()


@pytest.mark.parametrize(
    "switch",
    ["write_active_session_id", "prepare_bridge_dir"],
    ids=["rotation", "re_preparation"],
)
def test_active_session_switch_closes_allow_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, switch: str
) -> None:
    """Every path that changes the bridge's session closes its window.

    The new session's policies were never checked. Re-preparing the bridge for
    the session it already serves keeps the window.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "root")
    bridge_dir = prepare_bridge_dir("conv_old", bridge_id="bridge_rotation", workspace=tmp_path)
    generation = policy_allow_cache.generation(bridge_dir)
    policy_allow_cache.record(bridge_dir, generation, _NO_POLICY_ALLOW, requested_at=time.time())
    prepare_bridge_dir("conv_old", bridge_id="bridge_rotation", workspace=tmp_path)
    assert policy_allow_cache._read_state(bridge_dir)[0] > 0

    if switch == "write_active_session_id":
        claude_native_bridge.write_active_session_id(bridge_dir, "conv_new")
    else:
        prepare_bridge_dir("conv_new", bridge_id="bridge_rotation", workspace=tmp_path)

    assert policy_allow_cache._read_state(bridge_dir)[0] == 0


@pytest.mark.asyncio
async def test_hook_evaluate_endpoint_returns_deny_hook_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A DENY verdict comes back as ready-made PreToolUse hook output."""
    client = _ScriptedPolicyClient({"result": "POLICY_ACTION_DENY", "reason": "blocked by test"})
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    try:
        body = await asyncio.to_thread(
            _relay_request_raw,
            bridge_dir,
            "/hook/claude/evaluate-policy",
            _PRE_TOOL_USE_PAYLOAD,
        )
        output = json.loads(body)
        assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "blocked by test" in output["hookSpecificOutput"]["permissionDecisionReason"]
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_hook_evaluate_endpoint_fails_closed_on_unreachable_upstream(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Upstream failure asks for PreToolUse approval and stays open for PostToolUse."""
    client = _ScriptedPolicyClient(None)
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    try:
        body = await asyncio.to_thread(
            _relay_request_raw,
            bridge_dir,
            "/hook/claude/evaluate-policy",
            _PRE_TOOL_USE_PAYLOAD,
        )
        output = json.loads(body)
        assert output["hookSpecificOutput"]["permissionDecision"] == "ask"

        post_body = await asyncio.to_thread(
            _relay_request_raw,
            bridge_dir,
            "/hook/claude/evaluate-policy",
            {**_PRE_TOOL_USE_PAYLOAD, "hook_event_name": "PostToolUse", "tool_output": "x"},
        )
        assert post_body == "", "PostToolUse must fail open (tool already ran)"
    finally:
        relay.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error",
    [
        httpx.ConnectError("[Errno 8] nodename nor servname provided, or not known"),
        httpx.ConnectTimeout("connect timed out"),
    ],
)
async def test_hook_evaluate_endpoint_retries_connect_failures_within_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _policy_retry_clock: Mock, error: Exception
) -> None:
    """A prompt survives a connection failure lasting beyond three attempts."""
    client = _ScriptedPolicyClient(error, error, error, {"result": "POLICY_ACTION_ALLOW"})
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    try:
        body = await asyncio.to_thread(
            _relay_request_raw,
            bridge_dir,
            "/hook/claude/evaluate-policy",
            _USER_PROMPT_SUBMIT_PAYLOAD,
        )
        assert body == "", f"recovered lookup must let the prompt through, got {body!r}"
        assert client.calls == 4
        assert [call.args[0] for call in _policy_retry_clock.sleep.call_args_list] == [1, 2, 4]
        assert len({body["_omnigent_elicitation_id"] for body in client.bodies if body}) == 1
    finally:
        relay.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("hook_event", ["UserPromptSubmit", "PreToolUse", "PostToolUse"])
async def test_hook_evaluate_endpoint_exhausts_connect_retry_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _policy_retry_clock: Mock, hook_event: str
) -> None:
    """A sustained resolver failure retains each event's enforcement behavior."""
    client = _ScriptedPolicyClient(
        httpx.ConnectError("[Errno 8] nodename nor servname provided, or not known")
    )
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    try:
        body = await asyncio.to_thread(
            _relay_request_raw,
            bridge_dir,
            "/hook/claude/evaluate-policy",
            {
                **_PRE_TOOL_USE_PAYLOAD,
                **_USER_PROMPT_SUBMIT_PAYLOAD,
                "hook_event_name": hook_event,
                "tool_response": "done",
            },
        )
        if hook_event == "UserPromptSubmit":
            output = json.loads(body)
            assert output["decision"] == "block"
            assert "failing closed for this request" in output["reason"]
        elif hook_event == "PreToolUse":
            assert json.loads(body)["hookSpecificOutput"]["permissionDecision"] == "ask"
        else:
            assert body == "", "PostToolUse must still fail open"
        assert client.calls == 21
        assert [call.args[0] for call in _policy_retry_clock.sleep.call_args_list] == [
            1,
            2,
            4,
            8,
            *([10] * 16),
        ]
    finally:
        relay.close()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [401, 504, httpx.RequestError("no auth token"), httpx.ReadError("torn poll")],
)
async def test_hook_evaluate_endpoint_preserves_non_connect_retries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    _policy_retry_clock: Mock,
    failure: int | Exception,
) -> None:
    """Transient faults use the outage budget; permanent rejections stop immediately."""
    client = _ScriptedPolicyClient(failure)
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    try:
        body = await asyncio.to_thread(
            _relay_request_raw,
            bridge_dir,
            "/hook/claude/evaluate-policy",
            _PRE_TOOL_USE_PAYLOAD,
        )
        output = json.loads(body)
        assert output["hookSpecificOutput"]["permissionDecision"] == "ask"
        transient = failure == 504 or isinstance(failure, httpx.ReadError)
        assert client.calls == (21 if transient else 1)
        assert [call.args[0] for call in _policy_retry_clock.sleep.call_args_list] == (
            [1, 2, 4, 8, *([10] * 16)] if transient else []
        )
    finally:
        relay.close()


@pytest.mark.asyncio
async def test_curl_evaluate_policy_command_round_trips(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The generated curl hook command works against a live relay.

    Runs the exact PreToolUse command the settings install through
    /bin/sh: a DENY upstream must surface as deny hook output, and a
    bridge dir with no relay must replay stdin into the Python hook
    (which owns the direct-server path and fail-closed shaping).
    """
    # This test injects curl and date through PATH.
    monkeypatch.setenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", "0")
    client = _ScriptedPolicyClient({"result": "POLICY_ACTION_DENY", "reason": "curl says no"})
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    try:
        args = augment_claude_args((), bridge_dir=bridge_dir, ap_server_url="http://127.0.0.1:9")
        settings = _load_invocation_settings(args)
        pre_entries = [
            entry for entry in settings["hooks"]["PreToolUse"] if "matcher" not in entry
        ]
        command = pre_entries[0]["hooks"][0]["command"]
        assert "curl" in command and "evaluate-policy" in command
        # The Python hook must appear only as the relay-less fallback,
        # after the curl fast path.
        assert command.index("curl") < command.index("claude_native.hook")

        # Off-loop: the relay proxies through this test's event loop, so a
        # blocking subprocess.run here would deadlock the curl round trip.
        result = await asyncio.to_thread(
            subprocess.run,
            ["/bin/sh", "-c", command],
            input=json.dumps(_PRE_TOOL_USE_PAYLOAD),
            capture_output=True,
            text=True,
        )
        assert result.returncode == 0, result.stderr
        output = json.loads(result.stdout)
        assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "curl says no" in output["hookSpecificOutput"]["permissionDecisionReason"]

        # A failing curl replays stdin into the Python hook, which reaches the
        # same verdict through the relay's policy proxy.
        (bridge_dir / "bridge.json").write_text(
            json.dumps({"active_session_id": "conv_hook_eval"}), encoding="utf-8"
        )
        failing_bin = tmp_path / "failing-curl"
        failing_bin.mkdir()
        (failing_bin / "curl").write_text("#!/bin/sh\nexit 7\n", encoding="utf-8")
        (failing_bin / "curl").chmod(0o755)
        calls_before = client.calls
        result = await asyncio.to_thread(
            subprocess.run,
            ["/bin/sh", "-c", command],
            input=json.dumps(_PRE_TOOL_USE_PAYLOAD),
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": f"{failing_bin}{os.pathsep}{os.environ['PATH']}"},
        )
        assert result.returncode == 0, result.stderr
        output = json.loads(result.stdout)
        assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "curl says no" in output["hookSpecificOutput"]["permissionDecisionReason"]
        assert client.calls == calls_before + 1

        # Without curl on PATH, the command goes straight to the Python hook.
        no_curl_bin = tmp_path / "no-curl"
        no_curl_bin.mkdir()
        for tool in ("cat", "date", "env"):
            (no_curl_bin / tool).symlink_to(shutil.which(tool))
        result = await asyncio.to_thread(
            subprocess.run,
            ["/bin/sh", "-c", command],
            input=json.dumps(_PRE_TOOL_USE_PAYLOAD),
            capture_output=True,
            text=True,
            env={**os.environ, "PATH": str(no_curl_bin)},
        )
        assert result.returncode == 0, result.stderr
        assert "not found" not in result.stderr
        output = json.loads(result.stdout)
        assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert client.calls == calls_before + 2
    finally:
        relay.close()

    # No relay env file (fresh session before its first dispatched turn,
    # or runner gone): stdin replays into the Python hook, which takes
    # its direct-server path (unreachable here) and fails closed with
    # its own shaping — the pre-curl behavior.
    bare_dir = tmp_path / "no-relay"
    bare_dir.mkdir()
    args = augment_claude_args((), bridge_dir=bare_dir, ap_server_url="http://127.0.0.1:9")
    (bare_dir / "bridge.json").write_text(
        json.dumps({"active_session_id": "conv_no_relay"}), encoding="utf-8"
    )
    settings = _load_invocation_settings(args)
    pre_entries = [entry for entry in settings["hooks"]["PreToolUse"] if "matcher" not in entry]
    # Leave only a second of the hook's deadline for the refused-connection wait.
    clock_dir = tmp_path / "clock"
    clock_dir.mkdir()
    date = clock_dir / "date"
    date.write_text(f"#!/bin/sh\necho {int(time.time()) - 539}\n", encoding="utf-8")
    date.chmod(0o755)
    result = subprocess.run(
        ["/bin/sh", "-c", pre_entries[0]["hooks"][0]["command"]],
        input=json.dumps(_PRE_TOOL_USE_PAYLOAD),
        capture_output=True,
        text=True,
        timeout=60,
        env={**os.environ, "PATH": f"{clock_dir}{os.pathsep}{os.environ['PATH']}"},
    )
    assert result.returncode == 0, result.stderr
    output = json.loads(result.stdout)
    assert output["hookSpecificOutput"]["permissionDecision"] == "ask"
    assert output["hookSpecificOutput"]["permissionDecisionReason"]


@pytest.fixture
def unaccepting_relay_url() -> Iterator[str]:
    """Yield the URL of a relay that accepts no connections, like one whose runner is stuck.

    One unaccepted connection fills the listener's accept queue, so the kernel
    drops later connection attempts and curl's connect hangs.
    """
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen(0)
        with socket.create_connection(server.getsockname()):
            yield f"http://127.0.0.1:{server.getsockname()[1]}"


def test_policy_hook_runs_python_soon_when_the_relay_accepts_no_connections(
    tmp_path: Path, unaccepting_relay_url: str
) -> None:
    """The policy hook gives up on the connection after seconds, not its day-long ``--max-time``.

    Then it hands the event to the Python hook, which evaluates it without the relay.
    """
    python = tmp_path / "python"
    received = tmp_path / "python-stdin"
    python.write_text(f"#!/bin/sh\ncat > {shlex.quote(str(received))}\n", encoding="utf-8")
    python.chmod(0o755)
    settings = claude_native_bridge.build_hook_settings(
        tmp_path, python_executable=str(python), ap_server_url="http://127.0.0.1:9"
    )
    command = next(entry for entry in settings["hooks"]["PreToolUse"] if "matcher" not in entry)[
        "hooks"
    ][0]["command"]
    (tmp_path / "tool_relay.env").write_text(
        f"OMNIGENT_RELAY_URL='{unaccepting_relay_url}'\nOMNIGENT_RELAY_TOKEN='token'\n",
        encoding="utf-8",
    )

    result = subprocess.run(
        ["/bin/sh", "-c", command],
        input=json.dumps(_PRE_TOOL_USE_PAYLOAD),
        capture_output=True,
        text=True,
        timeout=20,
    )

    assert result.returncode == 0, result.stderr
    assert received.read_text() == json.dumps(_PRE_TOOL_USE_PAYLOAD)


@pytest.mark.asyncio
async def test_curl_evaluate_policy_command_keeps_the_relay_token_private(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The policy hook's curl gets the relay token from a here-doc, not its arguments.

    It also ignores the user's ``.curlrc`` and proxy settings: through the
    refusing proxy, the verdict would come from the Python fallback ("ask")
    instead of the relay ("deny").
    """
    # This test injects curl through PATH.
    monkeypatch.setenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", "0")
    client = _ScriptedPolicyClient({"result": "POLICY_ACTION_DENY", "reason": "curl says no"})
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    try:
        args = augment_claude_args((), bridge_dir=bridge_dir, ap_server_url="http://127.0.0.1:9")
        settings = _load_invocation_settings(args)
        command = next(
            entry for entry in settings["hooks"]["PreToolUse"] if "matcher" not in entry
        )["hooks"][0]["command"]
        relay_info = json.loads((bridge_dir / claude_native_bridge._TOOL_RELAY_FILE).read_text())
        home = tmp_path / "home"
        home.mkdir()
        trace = home / "trace.log"
        (home / ".curlrc").write_text(f'verbose\ntrace-ascii = "{trace}"\n', encoding="utf-8")
        bin_dir = tmp_path / "bin"
        bin_dir.mkdir()
        argv_file = tmp_path / "curl-argv"
        (bin_dir / "curl").write_text(
            "#!/bin/sh\n"
            f'printf "%s\\n" "$@" > {shlex.quote(str(argv_file))}\n'
            f'exec {shlex.quote(str(shutil.which("curl")))} "$@"\n',
            encoding="utf-8",
        )
        (bin_dir / "curl").chmod(0o755)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            refusing_proxy = f"http://127.0.0.1:{sock.getsockname()[1]}"
        env = {
            "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
            "HOME": str(home),
            **dict.fromkeys(
                ("ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy"), refusing_proxy
            ),
        }

        result = await asyncio.to_thread(
            subprocess.run,
            ["/bin/sh", "-c", command],
            input=json.dumps(_PRE_TOOL_USE_PAYLOAD),
            capture_output=True,
            text=True,
            env=env,
            timeout=60,
        )
    finally:
        relay.close()

    assert result.returncode == 0, result.stderr
    assert relay_info["token"] not in argv_file.read_text()
    assert not trace.exists()
    output = json.loads(result.stdout)
    assert output["hookSpecificOutput"]["permissionDecision"] == "deny"
    assert "curl says no" in output["hookSpecificOutput"]["permissionDecisionReason"]


_TERMINAL_ENV = {
    "OMNIGENT_TERMINAL_INSTANCE_ID": "a" * 32,
    "OMNIGENT_TERMINAL_LAUNCH_ID": "b" * 32,
    "OMNIGENT_TERMINAL_LAUNCH_SESSION_ID": "conv_lifecycle",
}


def _fake_hook_python(directory: Path) -> tuple[Path, Path]:
    """Write a stand-in Python that appends each run's arguments and stdin to a log."""
    script = directory / "python"
    runs = directory / "python-runs.log"
    script.write_text(
        "#!/bin/sh\n"
        f'printf "%s\\n" "$*" >> {shlex.quote(str(runs))}\n'
        f"/bin/cat >> {shlex.quote(str(runs))}\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script, runs


def _unmatched_hook_command(settings: dict[str, Any], event: str, marker: str) -> str:
    """Return the command of *event*'s catch-all hook whose command contains *marker*."""
    return next(
        hook["command"]
        for group in settings["hooks"][event]
        if "matcher" not in group
        for hook in group["hooks"]
        if marker in hook["command"]
    )


async def _run_hook_command(
    command: str, payload: dict[str, object], env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run a hook command through /bin/sh off-loop with *env* added to PATH."""
    return await asyncio.to_thread(
        subprocess.run,
        ["/bin/sh", "-c", command],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        env={"PATH": os.environ["PATH"], **env},
        timeout=60,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("has_startup_context", [False, True])
async def test_lifecycle_hooks_record_through_the_relay_without_starting_python(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_startup_context: bool
) -> None:
    """The lifecycle hook posts to the relay with curl.

    The relay does the Python hook's work: it records each event and its
    lifecycle evidence under the terminal's launch ids, and answers
    SessionStart with the session link.
    """
    from omnigent.conversation_browser import conversation_url

    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, _ScriptedPolicyClient({}))
    try:
        python, runs = _fake_hook_python(tmp_path)
        settings = claude_native_bridge.build_hook_settings(
            bridge_dir, python_executable=str(python), ap_server_url="http://127.0.0.1:9"
        )
        (bridge_dir / "bridge.json").write_text(
            json.dumps({"active_session_id": "conv_hook_eval"}), encoding="utf-8"
        )
        if has_startup_context:
            (bridge_dir / claude_native_bridge.CLAUDE_STARTUP_CONTEXT_FILE).write_text(
                "Startup guidance", encoding="utf-8"
            )
        lifecycle_hook = _unmatched_hook_command(
            settings, "UserPromptSubmit", "/hook/claude/event"
        )
        outputs = {}
        for event, extra in (
            ("SessionStart", {"source": "startup"}),
            ("UserPromptSubmit", {}),
            ("PreCompact", {"trigger": "manual"}),
        ):
            payload = {"hook_event_name": event, "session_id": "claude-1", **extra}
            result = await _run_hook_command(lifecycle_hook, payload, _TERMINAL_ENV)
            assert result.returncode == 0, result.stderr
            outputs[event] = result.stdout
    finally:
        relay.close()

    assert not runs.exists()
    assert claude_native_bridge.read_hook_events_since(bridge_dir, 0)[1] == [
        "SessionStart",
        "UserPromptSubmit",
        "PreCompact",
    ]
    assert json.loads(outputs["SessionStart"]) == {
        "systemMessage": "Open this session in Omnigent: "
        + conversation_url("http://127.0.0.1:9", "conv_hook_eval")
    }
    assert outputs["UserPromptSubmit"] == outputs["PreCompact"] == ""
    lifecycle = json.loads((bridge_dir / f"lifecycle-{'b' * 32}.json").read_text())
    assert lifecycle["terminal_instance_id"] == "a" * 32
    assert lifecycle["launch_session_id"] == "conv_lifecycle"
    assert [event["event_name"] for event in lifecycle["events"]] == [
        "SessionStart",
        "UserPromptSubmit",
        "PreCompact",
    ]


@pytest.mark.asyncio
async def test_relay_hook_preserves_main_pane_across_teammate_and_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, _ScriptedPolicyClient({}))
    try:
        settings = claude_native_bridge.build_hook_settings(bridge_dir)
        command = _unmatched_hook_command(settings, "SessionStart", "/hook/claude/event")
        for session_id, pane in (("main", "%1"), ("teammate", "%2"), ("replacement", "%1")):
            result = await _run_hook_command(
                command,
                {
                    "hook_event_name": "SessionStart",
                    "source": "startup",
                    "session_id": session_id,
                    "transcript_path": str(tmp_path / f"{session_id}.jsonl"),
                },
                {**_TERMINAL_ENV, "TMUX_PANE": pane},
            )
            assert result.returncode == 0, result.stderr
    finally:
        relay.close()

    assert read_transcript_path(bridge_dir) == tmp_path / "replacement.jsonl"
    assert read_claude_session_id(bridge_dir) == "replacement"
    assert read_seen_claude_session_ids(bridge_dir) == {"main", "replacement"}


@pytest.mark.asyncio
async def test_turn_ends_session_rotation_and_a_missing_relay_run_the_python_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Stop, and a SessionStart from ``/clear`` or ``/resume``, run the Python hook.

    Claude writes a turn's final message while its Stop hooks run, and Python's
    start-up keeps that message ahead of the Stop record. ``/clear`` and
    ``/resume`` can rotate the Omnigent session, which the Python hook does
    with the terminal's credentials. Once the relay is gone, every hook runs it.
    """
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, _ScriptedPolicyClient({}))
    python, runs = _fake_hook_python(tmp_path)
    settings = claude_native_bridge.build_hook_settings(
        bridge_dir, python_executable=str(python), ap_server_url="http://127.0.0.1:9"
    )
    lifecycle_hook = _unmatched_hook_command(settings, "SessionStart", "/hook/claude/event")
    try:
        for source in ("clear", "resume"):
            payload = {"hook_event_name": "SessionStart", "source": source, "session_id": "c-1"}
            result = await _run_hook_command(lifecycle_hook, payload, _TERMINAL_ENV)
            assert result.returncode == 0, result.stderr
        for event in ("Stop", "StopFailure"):
            stop_hook = _unmatched_hook_command(settings, event, "claude_native.hook")
            result = await _run_hook_command(stop_hook, {"hook_event_name": event}, _TERMINAL_ENV)
            assert result.returncode == 0, result.stderr
    finally:
        relay.close()
    prompt = {"hook_event_name": "UserPromptSubmit"}
    result = await _run_hook_command(lifecycle_hook, prompt, _TERMINAL_ENV)
    assert result.returncode == 0, result.stderr

    log = runs.read_text()
    assert log.count(f"-I -m omnigent.harnesses.claude_native.hook --bridge-dir {bridge_dir}") == 5
    assert '"source": "clear"' in log and '"source": "resume"' in log
    for event in ("Stop", "StopFailure", "UserPromptSubmit"):
        assert f'"hook_event_name": "{event}"' in log
    assert claude_native_bridge.read_hook_events_since(bridge_dir, 0)[1] == []


def test_lifecycle_hook_runs_python_only_when_the_relay_missed_the_event(tmp_path: Path) -> None:
    """Python records the event when curl couldn't send it, not after a dropped answer.

    A dropped answer can follow the relay recording the event, so Python would
    record it twice. An empty relay file leaves curl nowhere to send it.
    """
    python, runs = _fake_hook_python(tmp_path)
    settings = claude_native_bridge.build_hook_settings(tmp_path, python_executable=str(python))
    command = _unmatched_hook_command(settings, "UserPromptSubmit", "/hook/claude/event")
    payload = json.dumps({"hook_event_name": "UserPromptSubmit"})

    def run() -> None:
        result = subprocess.run(
            ["/bin/sh", "-c", command],
            input=payload,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, result.stderr

    received = threading.Event()
    with socket.socket() as server:
        server.bind(("127.0.0.1", 0))
        server.listen()

        def take_request_and_hang_up() -> None:
            connection, _ = server.accept()
            with connection:
                connection.recv(65536)
                received.set()

        thread = threading.Thread(target=take_request_and_hang_up, daemon=True)
        thread.start()
        (tmp_path / "tool_relay.env").write_text(
            f"OMNIGENT_RELAY_URL='http://127.0.0.1:{server.getsockname()[1]}'\n"
            "OMNIGENT_RELAY_TOKEN='token'\n",
            encoding="utf-8",
        )
        run()
        thread.join(timeout=5)
    assert received.is_set()
    assert not runs.exists()

    (tmp_path / "tool_relay.env").write_text("", encoding="utf-8")
    run()
    assert payload in runs.read_text()


@pytest.mark.parametrize("shell", ["/bin/sh", "bash", "zsh"])
def test_lifecycle_hook_runs_python_after_a_timeout_that_sent_nothing(
    tmp_path: Path, shell: str
) -> None:
    """curl exits 28 for a connect timeout too; only a timeout after sending skips Python.

    The stand-in curl answers like a real timeout: no body, the ``-w`` request
    size, exit 28. Request bytes sent mean the relay may have recorded the event.
    """
    if shutil.which(shell) is None:
        pytest.skip(f"{shell} is not installed")
    python, runs = _fake_hook_python(tmp_path)
    # This test injects curl through PATH.
    with pytest.MonkeyPatch.context() as guard_off:
        guard_off.setenv("OMNIGENT_CLAUDE_CONFIG_EDIT_GUARD_ENABLED", "0")
        settings = claude_native_bridge.build_hook_settings(
            tmp_path, python_executable=str(python)
        )
    command = _unmatched_hook_command(settings, "UserPromptSubmit", "/hook/claude/event")
    payload = json.dumps({"hook_event_name": "UserPromptSubmit"})
    (tmp_path / "tool_relay.env").write_text(
        "OMNIGENT_RELAY_URL='http://127.0.0.1:9'\nOMNIGENT_RELAY_TOKEN='token'\n",
        encoding="utf-8",
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    (bin_dir / "curl").write_text(
        '#!/bin/sh\ncat >/dev/null\nprintf "\\n%s" "$SENT"\nexit 28\n', encoding="utf-8"
    )
    (bin_dir / "curl").chmod(0o755)

    def run(sent: str) -> None:
        env = {**os.environ, "PATH": f"{bin_dir}:{os.environ['PATH']}", "SENT": sent}
        result = subprocess.run(
            [shell, "-c", command],
            input=payload,
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=env,
        )
        assert result.returncode == 0, result.stderr

    run("149")
    assert not runs.exists(), "a timeout after sending would record the event twice"
    run("0")
    assert payload in runs.read_text()


def test_lifecycle_hook_runs_python_soon_when_the_relay_accepts_no_connections(
    tmp_path: Path, unaccepting_relay_url: str
) -> None:
    """The connect timeout ends the wait, and Python records the event the relay never got."""
    python, runs = _fake_hook_python(tmp_path)
    settings = claude_native_bridge.build_hook_settings(tmp_path, python_executable=str(python))
    command = _unmatched_hook_command(settings, "UserPromptSubmit", "/hook/claude/event")
    payload = json.dumps({"hook_event_name": "UserPromptSubmit"})
    (tmp_path / "tool_relay.env").write_text(
        f"OMNIGENT_RELAY_URL='{unaccepting_relay_url}'\nOMNIGENT_RELAY_TOKEN='token'\n",
        encoding="utf-8",
    )

    started = time.monotonic()
    result = subprocess.run(
        ["/bin/sh", "-c", command],
        input=payload,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )

    assert result.returncode == 0, result.stderr
    assert payload in runs.read_text()
    assert time.monotonic() - started < 8, "the hook waited out its 10-second --max-time"


@pytest.mark.asyncio
async def test_relay_hook_failures_reach_the_sessions_hook_stderr_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A relay-side recording failure is written where the Python hook's stderr goes.

    The forwarder reports that file's lines with the session id.
    """
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, _ScriptedPolicyClient({}))
    try:
        python, runs = _fake_hook_python(tmp_path)
        settings = claude_native_bridge.build_hook_settings(
            bridge_dir, python_executable=str(python)
        )
        command = _unmatched_hook_command(settings, "UserPromptSubmit", "/hook/claude/event")
        (bridge_dir / claude_native_bridge._HOOKS_FILE).mkdir()
        result = await _run_hook_command(command, {"hook_event_name": "UserPromptSubmit"}, {})
    finally:
        relay.close()

    assert result.returncode == 0, result.stderr
    assert not runs.exists()
    stderr_file = bridge_dir / claude_native_bridge.OBSERVER_HOOK_STDERR_FILE
    assert "omnigent claude hook: failed to record hook" in stderr_file.read_text()


@pytest.mark.parametrize("startup", [False, True], ids=["pending-notice", "startup"])
def test_framework_context_hook_starts_python_only_for_pending_context(
    tmp_path: Path, startup: bool
) -> None:
    """Without framework context the shell answers the hook.

    The terminal-side Python hook consumes prompt notices and retains startup
    context for later SessionStart events.
    """
    event_name = "SessionStart" if startup else "UserPromptSubmit"
    subcommand = "startup-context" if startup else "framework-context"
    filename = (
        claude_native_bridge.CLAUDE_STARTUP_CONTEXT_FILE
        if startup
        else claude_native_bridge.CLAUDE_FRAMEWORK_CONTEXT_FILE
    )
    fake_python, runs = _fake_hook_python(tmp_path)
    fake_settings = claude_native_bridge.build_hook_settings(
        tmp_path, python_executable=str(fake_python)
    )
    fake_hook = _unmatched_hook_command(fake_settings, event_name, subcommand)
    real_hook = _unmatched_hook_command(
        claude_native_bridge.build_hook_settings(tmp_path), event_name, subcommand
    )
    payload = json.dumps({"hook_event_name": event_name})

    def run(command: str) -> str:
        result = subprocess.run(
            ["/bin/sh", "-c", command],
            input=payload,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        return result.stdout

    assert run(fake_hook) == ""
    assert not runs.exists()
    context_file = tmp_path / filename
    context_file.write_text("generated context", encoding="utf-8")
    outputs = [run(real_hook), run(real_hook)]

    assert json.loads(outputs[0]) == {
        "hookSpecificOutput": {
            "hookEventName": event_name,
            "additionalContext": "generated context",
        }
    }
    assert outputs[1] == (outputs[0] if startup else "")
    assert context_file.exists() == startup
    context_file.unlink(missing_ok=True)
    assert run(fake_hook) == ""
    assert not runs.exists()


@pytest.mark.asyncio
async def test_pi_extension_ui_relay_path_proxies_to_session_hook(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The tool relay forwards ``/hook/pi/extension-ui`` to the session hook."""

    client = _ScriptedPolicyClient({"type": "extension_ui_response", "confirmed": True})
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, client)
    try:
        body = await asyncio.to_thread(
            _relay_request_raw,
            bridge_dir,
            "/hook/pi/extension-ui",
            {
                "elicitation_id": "elicit_pi_" + "ab" * 16,
                "request": {"method": "confirm", "title": "Clear?", "message": "Lost."},
            },
        )
        assert json.loads(body) == {"type": "extension_ui_response", "confirmed": True}
        assert client.urls == ["/v1/sessions/conv_hook_eval/hooks/pi-extension-ui"]
        assert client.bodies[0]["elicitation_id"] == "elicit_pi_" + "ab" * 16
    finally:
        relay.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["/hook/pi/extension-ui", "/policies/evaluate"])
@pytest.mark.parametrize("extra_bytes", [False, True])
async def test_parked_relay_request_disconnect_cancels_upstream_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, extra_bytes: bool, path: str
) -> None:
    """Client EOF or pipelined bytes release the upstream wait without spinning."""
    started, cancelled = asyncio.Event(), asyncio.Event()

    class WaitingClient:
        async def post(self, url, json):
            started.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()

    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, WaitingClient())
    info = json.loads((bridge_dir / claude_native_bridge._TOOL_RELAY_FILE).read_text())
    from urllib.parse import urlsplit

    url = urlsplit(info["url"])
    _, writer = await asyncio.open_connection(url.hostname, url.port)
    try:
        body = json.dumps({"elicitation_id": "cancel-check", "request": {"method": "confirm"}})
        writer.write(
            (
                f"POST {path} HTTP/1.1\r\n"
                f"Host: {url.netloc}\r\nAuthorization: Bearer {info['token']}\r\n"
                f"Content-Type: application/json\r\nContent-Length: {len(body)}\r\n\r\n{body}"
            ).encode()
        )
        await writer.drain()
        await asyncio.wait_for(started.wait(), timeout=5)
        if extra_bytes:
            writer.write(b"unexpected pipelined bytes")
            await writer.drain()
        else:
            writer.close()
        await asyncio.wait_for(cancelled.wait(), timeout=2)
    finally:
        writer.close()
        with suppress(ConnectionResetError):
            await writer.wait_closed()
        relay.close()


@pytest.mark.asyncio
async def test_policy_evaluate_relay_keeps_a_waiting_hook_connected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A native hook waiting quietly on ``/policies/evaluate`` still gets its verdict."""
    from omnigent.native.native_policy_hook import (
        post_evaluate_with_retry,
        relay_policy_evaluate_url,
    )

    verdict = {"result": "POLICY_ACTION_ALLOW"}
    verdict_body = json.dumps(verdict).encode()

    class SlowClient:
        def __init__(self) -> None:
            self.calls = 0

        async def post(self, url, json):
            self.calls += 1
            # Several of the relay's disconnect checks pass while the card waits.
            await asyncio.sleep(0.5)
            return SimpleNamespace(
                status_code=200,
                content=verdict_body,
                headers={"Content-Type": "application/json"},
            )

    policy_client = SlowClient()
    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, policy_client)
    info = json.loads((bridge_dir / claude_native_bridge._TOOL_RELAY_FILE).read_text())
    try:
        response, error = await asyncio.to_thread(
            post_evaluate_with_retry,
            relay_policy_evaluate_url(info["url"]),
            {"Authorization": f"Bearer {info['token']}"},
            _PRE_TOOL_USE_PAYLOAD,
            15.0,
            "evaluate-policy hook",
        )
        assert error is None
        assert response is not None and response.json() == verdict
        assert policy_client.calls == 1
    finally:
        relay.close()


# ── owner-pid marker + orphan prune (bridge-dir reaping) ────────────────────


def test_prepare_bridge_dir_writes_owner_pid_marker(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """prepare_bridge_dir records the creating pid so the periodic sweep can
    prune the dir only when its owner is provably dead."""
    from omnigent.harnesses.claude_native.bridge import prepare_bridge_dir

    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", tmp_path / "claude-native"
    )
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)

    bridge_dir = prepare_bridge_dir("conv_owner", workspace=tmp_path)

    assert (bridge_dir / "owner.pid").read_text(encoding="utf-8").splitlines()[0] == str(
        os.getpid()
    )


def test_prune_orphaned_bridge_dirs_only_removes_dead_owners(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Prune removes only provably-dead-owner dirs; live and unmarked survive."""
    from omnigent.harnesses.claude_native.bridge import prune_orphaned_bridge_dirs

    root = tmp_path / "claude-native"
    root.mkdir(parents=True)
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT", root)

    dead_dir = root / "deadowner"
    dead_dir.mkdir()
    write_dead_owner_marker(dead_dir / "owner.pid")

    live_dir = root / "liveowner"
    live_dir.mkdir()
    (live_dir / "owner.pid").write_text(str(os.getpid()), encoding="utf-8")

    unmarked_dir = root / "unmarked"
    unmarked_dir.mkdir()

    pruned = prune_orphaned_bridge_dirs()

    assert pruned == 1
    assert not dead_dir.exists()
    assert live_dir.exists()
    assert unmarked_dir.exists()


# ── /btw side-chat overlay parsing ─────────────────────────────────

_BTW_BORDER = "▔" * 120
_BTW_COMPLETE_FOOTER = "    ↑/↓ to scroll · c to copy · f to fork · Esc to close"


def _btw_pane(*body_lines: str, rows: int = 40) -> str:
    """
    Build a captured-pane string with a ``/btw`` overlay at the bottom.

    Pads inert scrollback above the ``▔`` overlay border so the capture is
    *rows* tall, as ``capture-pane`` returns every row of the pane.

    :param body_lines: Overlay lines below the border (questions, answer,
        footer), verbatim.
    :param rows: Pane height, e.g. ``14``.
    :returns: A synthetic pane string for the parser under test.
    """
    overlay = [_BTW_BORDER, *"\n".join(body_lines).splitlines()]
    scrollback = [f"scrollback line {n}" for n in range(rows - len(overlay))]
    return "\n".join([*scrollback, *overlay])


@pytest.mark.parametrize(
    "footer",
    [
        "    ↑/↓ to scroll · c to copy · f to fork · Esc to close",
        "    ↑/↓ to scroll · c to copy · f to fork · Esc to\n    close",
        "    ↑/↓ to scroll · c to copy · f to\n    fork · Esc to close",
        *[
            "\n".join(
                _BTW_COMPLETE_FOOTER[start : start + width]
                for start in range(0, len(_BTW_COMPLETE_FOOTER), width)
            )
            for width in range(20, len(_BTW_COMPLETE_FOOTER))
        ],
    ],
    ids=[
        "one-row",
        "wrapped-close",
        "wrapped-fork",
        *[f"columns-{width}" for width in range(20, len(_BTW_COMPLETE_FOOTER))],
    ],
)
def test_btw_overlay_parses_completed_single_turn(footer: str) -> None:
    """A settled single-turn overlay yields its question and answer."""
    pane = _btw_pane(
        "",
        "    /btw is this backward compatible?",
        "",
        "      Yes, the public API is unchanged.",
        "",
        footer,
    )
    overlay = claude_native_bridge._btw_overlay_from_pane(pane)
    assert overlay is not None
    assert overlay.question == "/btw is this backward compatible?"
    assert overlay.answer == "Yes, the public API is unchanged."
    assert overlay.truncated is False


def test_btw_overlay_flags_an_answer_clipped_by_a_short_pane() -> None:
    """A 14-row pane shows 5 rows of a 12-line answer, under the fixed span threshold."""
    pane = _btw_pane(
        "",
        "    /btw list the numbers 1 to 12, one per line",
        "",
        *[f"      {n}" for n in range(1, 6)],
        "",
        "    ↑/↓ to scroll · c to copy · f to fork · Esc to close",
        rows=14,
    )
    overlay = claude_native_bridge._btw_overlay_from_pane(pane)
    assert overlay is not None
    assert overlay.answer == "1\n2\n3\n4\n5"
    assert overlay.truncated is True


_BTW_HISTORY_HINTS = pytest.mark.parametrize(
    "history_hint",
    ["←/→ to switch", "⇧←/→ to browse", "⇧ ←/→ to browse"],
    ids=["switch", "shift-browse", "shift-space-browse"],
)


@_BTW_HISTORY_HINTS
def test_btw_overlay_takes_current_turn_and_flags_truncation(history_hint: str) -> None:
    """
    With stacked side turns, only the LAST question is taken, and a tall
    overflowing overlay is flagged truncated.
    """
    answer_lines = [f"      {n} = word{n}" for n in range(1, 16)]
    pane = _btw_pane(
        "    /btw earlier question",
        "    /btw list many numbers",
        "",
        *answer_lines,
        "",
        f"    {history_hint} · c to copy · f to fork · x to clear history · Esc to close",
    )
    overlay = claude_native_bridge._btw_overlay_from_pane(pane)
    assert overlay is not None
    assert overlay.question == "/btw list many numbers"
    assert overlay.answer.splitlines()[0] == "1 = word1"
    assert "earlier question" not in overlay.answer
    assert overlay.truncated is True


@_BTW_HISTORY_HINTS
def test_btw_overlay_none_while_generating(history_hint: str) -> None:
    """An overlay still generating (Answering… / no copy·fork) is skipped."""
    pane = _btw_pane(
        "    /btw write a long thing",
        "      ✻ Answering…",
        f"    {history_hint} · x to clear history · Esc to close",
    )
    assert claude_native_bridge._btw_overlay_from_pane(pane) is None


def test_btw_overlay_none_without_overlay() -> None:
    """A plain composer pane (no overlay footer) yields None."""
    pane = "\n".join(
        [
            "some transcript output",
            "─" * 80,
            "❯ ",
            "─" * 80,
            "  Opus 4.8 (1M) │ high │ 0/1M $0.00 │ git:main",
        ]
    )
    assert claude_native_bridge._btw_overlay_from_pane(pane) is None


def test_btw_overlay_preserves_relative_indentation() -> None:
    """Dedent strips the fixed margin but keeps nested structure."""
    pane = _btw_pane(
        "    /btw show a nested list",
        "",
        "      - top",
        "        - nested",
        "",
        "    ↑/↓ to scroll · c to copy · f to fork · Esc to close",
    )
    overlay = claude_native_bridge._btw_overlay_from_pane(pane)
    assert overlay is not None
    assert overlay.answer == "- top\n  - nested"


@_BTW_HISTORY_HINTS
@pytest.mark.parametrize("close_hint", ["Esc to close", "Esc to\n    close"])
def test_btw_overlay_present_matches_settled_multiturn_and_generating(
    close_hint: str, history_hint: str
) -> None:
    """The dismiss guard matches every /btw overlay state, settled or not."""
    settled = _btw_pane(
        "    /btw q",
        "",
        "      A",
        "",
        f"    ↑/↓ to scroll · c to copy · f to fork · {close_hint}",
    )
    multiturn = _btw_pane(
        "    /btw q1",
        "    /btw q2",
        "",
        "      A",
        f"    {history_hint} · c to copy · f to fork · x to clear history · {close_hint}",
    )
    generating = _btw_pane(
        "    /btw q",
        "      ✻ Answering…",
        f"    {history_hint} · x to clear history · {close_hint}",
    )
    for pane in (settled, multiturn, generating):
        assert claude_native_bridge._btw_overlay_present(pane) is True
        assert claude_native_bridge._ESCAPE_DISMISS_HINT.search(pane)


@_BTW_HISTORY_HINTS
def test_btw_overlay_present_from_history_footer_alone(history_hint: str) -> None:
    """Stacked side turns are recognised by the history hint without copy/fork or a spinner."""
    pane = _btw_pane(
        "    /btw q1", "    /btw q2", f"    {history_hint} · x to clear history · Esc to close"
    )
    assert claude_native_bridge._btw_overlay_present(pane) is True


@pytest.mark.parametrize("quoted_overlay", ["none", "one-row", "wrapped"])
def test_btw_overlay_present_false_on_bare_composer(quoted_overlay: str) -> None:
    """No /btw footer → no Escape (a blind Escape would cancel a turn)."""
    pane = "\n".join(
        [
            "some transcript output",
            "─" * 80,
            "❯ ",
            "─" * 80,
            "  Opus 4.8 (1M) │ high │ 0/1M $0.00 │ git:main",
        ]
    )
    if quoted_overlay != "none":
        overlay = _WRAPPED_BTW_PANE
        if quoted_overlay == "one-row":
            overlay = overlay.replace("Esc to\n    close", "Esc to close")
        pane = overlay + "\n" + pane
    assert claude_native_bridge._btw_overlay_present(pane) is False
    assert claude_native_bridge._btw_overlay_from_pane(pane) is None


def test_dismiss_btw_overlay_closes_a_wrapped_panel(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Closing Quick Answer in Chat also closes the narrow terminal panel."""
    bridge_dir = _picker_bridge_dir(tmp_path)
    sends = _fake_tmux(monkeypatch, [_WRAPPED_BTW_PANE])

    assert claude_native_bridge.dismiss_btw_overlay(bridge_dir) is True
    assert sends == [["send-keys", "-t", "claude:0.0", "Escape"]]


# ---------------------------------------------------------------------------
# Bridge HTTP server bind/advertise behavior.
#
# The servers default to loopback (127.0.0.1). Sandbox backends with SSRF
# hardening (e.g. OpenShell) deny loopback destinations unconditionally, so a
# loopback-advertised relay is unreachable from hook subprocesses inside such
# a sandbox; that integrator opts into an all-interfaces bind via
# OMNIGENT_BRIDGE_BIND_HOST="0.0.0.0", which advertises the host's routable
# address. Ports come from a stable, allowlistable pool.
# ---------------------------------------------------------------------------


async def _noop_relay_executor(name: str, arguments: dict[str, object]) -> dict[str, object]:
    """Accept any relayed tool call; these tests only exercise binding."""
    del name, arguments
    return {}


def _relay_tools() -> list[dict[str, Any]]:
    """Minimal tool list for a relay advertisement."""
    return [{"name": "sys_noop", "description": "", "parameters": {"type": "object"}}]


@pytest.fixture
def _no_ambient_bridge_network(monkeypatch: pytest.MonkeyPatch) -> None:
    """Isolate bind/advertise decisions from ambient host environment."""
    monkeypatch.delenv(claude_native_bridge.BRIDGE_BIND_HOST_ENV_VAR, raising=False)
    monkeypatch.delenv(claude_native_bridge.BRIDGE_PORT_POOL_ENV_VAR, raising=False)


@pytest.mark.usefixtures("_no_ambient_bridge_network")
async def test_tool_relay_defaults_to_loopback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """With no override the relay stays loopback-only, even given a routable IP.

    Loopback is the default posture so an ordinary host keeps the relay off
    every other interface. A routable address is present here (mocked) to
    prove detection alone never widens the bind without the opt-in.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._routable_local_address",
        lambda: "203.0.113.9",
    )
    bridge_dir = prepare_bridge_dir("conv_default_loopback", workspace=tmp_path)
    relay = start_tool_relay(
        bridge_dir=bridge_dir,
        tools=_relay_tools(),
        tool_executor=_noop_relay_executor,
        loop=asyncio.get_running_loop(),
    )
    try:
        relay_file = bridge_dir / claude_native_bridge._TOOL_RELAY_FILE
        info = json.loads(relay_file.read_text(encoding="utf-8"))
        assert info["url"].startswith("http://127.0.0.1:"), (
            "detecting a routable address must not widen the default bind"
        )
        env_text = (bridge_dir / claude_native_bridge._TOOL_RELAY_ENV_FILE).read_text(
            encoding="utf-8"
        )
        assert "OMNIGENT_RELAY_URL='http://127.0.0.1:" in env_text
    finally:
        relay.close()
    assert not (bridge_dir / claude_native_bridge._TOOL_RELAY_FILE).exists(), (
        "close() must recognise its own advertisement and unlink it"
    )


@pytest.mark.usefixtures("_no_ambient_bridge_network")
async def test_all_interfaces_opt_in_advertises_routable_host_reachable_locally(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """OMNIGENT_BRIDGE_BIND_HOST=0.0.0.0 advertises the routable host.

    This is the sandbox integrator's opt-in: a loopback advertisement is
    unreachable from an SSRF-hardened sandbox, so the relay must advertise a
    routable host while still binding all interfaces. TEST-NET-3 stands in for
    the detected routable address; it is deliberately not locally bindable,
    proving the server listens on all interfaces rather than on the advertised
    address itself, so loopback consumers keep working.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._routable_local_address",
        lambda: "203.0.113.9",
    )
    monkeypatch.setenv(claude_native_bridge.BRIDGE_BIND_HOST_ENV_VAR, "0.0.0.0")
    bridge_dir = prepare_bridge_dir("conv_routable_bind", workspace=tmp_path)
    relay = start_tool_relay(
        bridge_dir=bridge_dir,
        tools=_relay_tools(),
        tool_executor=_noop_relay_executor,
        loop=asyncio.get_running_loop(),
    )
    try:
        relay_file = bridge_dir / claude_native_bridge._TOOL_RELAY_FILE
        info = json.loads(relay_file.read_text(encoding="utf-8"))
        port = int(info["url"].rsplit(":", 1)[1])
        assert info["url"] == f"http://203.0.113.9:{port}", (
            "relay advertised a non-routable URL; sandboxed hooks cannot reach it"
        )
        env_text = (bridge_dir / claude_native_bridge._TOOL_RELAY_ENV_FILE).read_text(
            encoding="utf-8"
        )
        assert f"OMNIGENT_RELAY_URL='http://203.0.113.9:{port}'" in env_text
        # Bound on all interfaces: local (loopback) consumers keep working
        # even though the advertised host is not bindable here.
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            pass
    finally:
        relay.close()
    assert not (bridge_dir / claude_native_bridge._TOOL_RELAY_FILE).exists(), (
        "close() must recognise its own routable-host advertisement and unlink it"
    )


@pytest.mark.usefixtures("_no_ambient_bridge_network")
async def test_all_interfaces_opt_in_falls_back_to_loopback_advertise(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The 0.0.0.0 opt-in advertises loopback when no routable address exists.

    Binding all interfaces still includes loopback, so a local consumer keeps
    working; a sandbox that filters loopback cannot be helped when the host has
    no routable interface, but that is a misconfiguration, not this fix's path.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._routable_local_address",
        lambda: None,
    )
    monkeypatch.setenv(claude_native_bridge.BRIDGE_BIND_HOST_ENV_VAR, "0.0.0.0")
    bridge_dir = prepare_bridge_dir("conv_loopback_fallback", workspace=tmp_path)
    relay = start_tool_relay(
        bridge_dir=bridge_dir,
        tools=_relay_tools(),
        tool_executor=_noop_relay_executor,
        loop=asyncio.get_running_loop(),
    )
    try:
        info = json.loads(
            (bridge_dir / claude_native_bridge._TOOL_RELAY_FILE).read_text(encoding="utf-8")
        )
        assert info["url"].startswith("http://127.0.0.1:")
    finally:
        relay.close()


@pytest.mark.usefixtures("_no_ambient_bridge_network")
async def test_tool_relay_bind_host_override_pins_advertised_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An explicit bind-host override wins over routable-address detection."""
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._routable_local_address",
        lambda: "203.0.113.9",
    )
    monkeypatch.setenv(claude_native_bridge.BRIDGE_BIND_HOST_ENV_VAR, "127.0.0.1")
    bridge_dir = prepare_bridge_dir("conv_pinned_bind", workspace=tmp_path)
    relay = start_tool_relay(
        bridge_dir=bridge_dir,
        tools=_relay_tools(),
        tool_executor=_noop_relay_executor,
        loop=asyncio.get_running_loop(),
    )
    try:
        info = json.loads(
            (bridge_dir / claude_native_bridge._TOOL_RELAY_FILE).read_text(encoding="utf-8")
        )
        assert info["url"].startswith("http://127.0.0.1:")
    finally:
        relay.close()


@pytest.mark.usefixtures("_no_ambient_bridge_network")
async def test_relay_ports_draw_from_stable_pool_with_bind_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pool ports are allocated with bind-retry, then fall back to ephemeral.

    A sandbox network policy allowlists exact host+port pairs, so relay ports
    must come from the configured pool. Multiple bridge servers run per host
    (MCP ingress + one relay per session), so an occupied pool port is skipped
    rather than fatal, and an exhausted pool degrades to an OS-assigned port
    instead of refusing to start. The bind host is pinned to loopback so the
    test occupies and probes ports on a single interface.
    """
    monkeypatch.setenv(claude_native_bridge.BRIDGE_BIND_HOST_ENV_VAR, "127.0.0.1")
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen(1)
        taken_port = int(taken.getsockname()[1])
        with socket.socket() as probe:
            probe.bind(("127.0.0.1", 0))
            free_port = int(probe.getsockname()[1])
        monkeypatch.setenv(
            claude_native_bridge.BRIDGE_PORT_POOL_ENV_VAR, f"{taken_port},{free_port}"
        )

        first_dir = prepare_bridge_dir("conv_pool_first", workspace=tmp_path)
        first = start_tool_relay(
            bridge_dir=first_dir,
            tools=_relay_tools(),
            tool_executor=_noop_relay_executor,
            loop=asyncio.get_running_loop(),
        )
        second = None
        try:
            first_info = json.loads(
                (first_dir / claude_native_bridge._TOOL_RELAY_FILE).read_text(encoding="utf-8")
            )
            assert first_info["url"] == f"http://127.0.0.1:{free_port}", (
                "relay must skip the occupied pool port and bind the next one"
            )

            second_dir = prepare_bridge_dir("conv_pool_second", workspace=tmp_path)
            second = start_tool_relay(
                bridge_dir=second_dir,
                tools=_relay_tools(),
                tool_executor=_noop_relay_executor,
                loop=asyncio.get_running_loop(),
            )
            second_info = json.loads(
                (second_dir / claude_native_bridge._TOOL_RELAY_FILE).read_text(encoding="utf-8")
            )
            second_port = int(second_info["url"].rsplit(":", 1)[1])
            assert second_port not in (taken_port, free_port), (
                "an exhausted pool must degrade to an OS-assigned port, not rebind"
            )
        finally:
            first.close()
            if second is not None:
                second.close()


def test_bridge_port_pool_env_parsing(monkeypatch: pytest.MonkeyPatch) -> None:
    """The pool override accepts ports and inclusive ranges; junk is ignored."""
    monkeypatch.setenv(claude_native_bridge.BRIDGE_PORT_POOL_ENV_VAR, "28800-28802,29000")
    assert claude_native_bridge._bridge_port_pool() == (28800, 28801, 28802, 29000)
    monkeypatch.setenv(claude_native_bridge.BRIDGE_PORT_POOL_ENV_VAR, "not-ports")
    assert (
        claude_native_bridge._bridge_port_pool() == claude_native_bridge.DEFAULT_BRIDGE_PORT_POOL
    )
    monkeypatch.setenv(claude_native_bridge.BRIDGE_PORT_POOL_ENV_VAR, "70000")
    assert (
        claude_native_bridge._bridge_port_pool() == claude_native_bridge.DEFAULT_BRIDGE_PORT_POOL
    )
    monkeypatch.delenv(claude_native_bridge.BRIDGE_PORT_POOL_ENV_VAR, raising=False)
    assert (
        claude_native_bridge._bridge_port_pool() == claude_native_bridge.DEFAULT_BRIDGE_PORT_POOL
    )


@pytest.mark.usefixtures("_no_ambient_bridge_network")
def test_http_ingress_all_interfaces_opt_in_advertises_routable_host(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The MCP control ingress shares the relay's bind/advertise rules.

    It is the bridge's second HTTP bind site; leaving it loopback-only under
    the 0.0.0.0 opt-in would reintroduce the sandbox fail-closed path for
    tools-changed control calls.
    """
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._routable_local_address",
        lambda: "203.0.113.9",
    )
    monkeypatch.setenv(claude_native_bridge.BRIDGE_BIND_HOST_ENV_VAR, "0.0.0.0")
    bridge_dir = prepare_bridge_dir("conv_ingress_bind", workspace=tmp_path)
    notifications: queue.Queue[dict[str, object] | None] = queue.Queue()
    httpd = claude_native_bridge._start_http_ingress(bridge_dir, "test-token", notifications)
    try:
        info = json.loads(
            (bridge_dir / claude_native_bridge._SERVER_FILE).read_text(encoding="utf-8")
        )
        port = int(info["url"].rsplit(":", 1)[1])
        assert info["url"] == f"http://203.0.113.9:{port}"
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            pass
        connection = claude_native_bridge._control_connection(info)
        assert (connection.host, connection.port) == ("203.0.113.9", port)
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.fixture
def _short_harness_socket_root(monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    """Point the harness socket root at a short ``/tmp`` dir (``sun_path`` caps at 104 bytes)."""
    with tempfile.TemporaryDirectory(prefix="og-mcp-", dir="/tmp") as root:
        monkeypatch.setenv("OMNIGENT_HARNESS_TMP_PARENT", root)
        yield Path(root)


@pytest.mark.usefixtures("_no_ambient_bridge_network")
def test_http_ingress_defaults_to_unix_socket(
    tmp_path: Path, _short_harness_socket_root: Path
) -> None:
    """Without the bind-host override the control ingress opens no TCP port.

    Remote-dev port forwarders mirror every loopback listener to the laptop
    and cap how many they will, so the per-``serve-mcp`` control endpoint
    lives on a Unix socket: ``post_tools_changed`` reaches it there, and
    closing the server removes the socket file.
    """
    bridge_dir = prepare_bridge_dir("conv_ingress_uds", workspace=tmp_path)
    notifications: queue.Queue[dict[str, object] | None] = queue.Queue()
    httpd = claude_native_bridge._start_http_ingress(bridge_dir, "test-token", notifications)
    try:
        info = json.loads(
            (bridge_dir / claude_native_bridge._SERVER_FILE).read_text(encoding="utf-8")
        )
        assert "url" not in info
        socket_path = Path(info["socket"])
        assert socket_path == _short_harness_socket_root / f"mcp-{os.getpid()}.sock"
        assert socket_path.stat().st_mode & 0o777 == 0o600
        post_tools_changed(bridge_dir, timeout_s=5.0)
        assert notifications.get(timeout=5.0) == {
            "jsonrpc": "2.0",
            "method": "notifications/tools/list_changed",
            "params": {},
        }
    finally:
        httpd.shutdown()
        httpd.server_close()
    assert not socket_path.exists()


@pytest.mark.usefixtures("_no_ambient_bridge_network")
def test_http_ingress_reaps_sockets_of_dead_owners(
    tmp_path: Path, _short_harness_socket_root: Path
) -> None:
    """A killed pane leaves its ``serve-mcp`` socket behind; the next start reaps it by pid.

    A socket whose owner is still alive belongs to another live session and stays.
    """
    exited = subprocess.Popen([sys.executable, "-c", ""])
    exited.wait(timeout=30)
    stale = _short_harness_socket_root / f"mcp-{exited.pid}.sock"
    live = _short_harness_socket_root / f"mcp-{os.getppid()}.sock"
    stale.touch()
    live.touch()
    bridge_dir = prepare_bridge_dir("conv_ingress_reap", workspace=tmp_path)
    notifications: queue.Queue[dict[str, object] | None] = queue.Queue()
    httpd = claude_native_bridge._start_http_ingress(bridge_dir, "test-token", notifications)
    try:
        assert not stale.exists()
        assert live.exists()
        assert (_short_harness_socket_root / f"mcp-{os.getpid()}.sock").exists()
    finally:
        httpd.shutdown()
        httpd.server_close()


@pytest.mark.usefixtures("_no_ambient_bridge_network")
def test_http_ingress_refuses_symlinked_socket_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _short_harness_socket_root: Path
) -> None:
    """A pre-created root that is a symlink is refused, not silently reused.

    ``mkdir(exist_ok=True)`` would trust whatever another local user planted at
    the socket root; the ingress validates it like a bridge ancestor instead.
    """
    real = _short_harness_socket_root / "real"
    real.mkdir(mode=0o700)
    link = _short_harness_socket_root / "link"
    link.symlink_to(real)
    monkeypatch.setenv("OMNIGENT_HARNESS_TMP_PARENT", str(link))
    bridge_dir = prepare_bridge_dir("conv_ingress_symlink", workspace=tmp_path)
    notifications: queue.Queue[dict[str, object] | None] = queue.Queue()
    with pytest.raises(RuntimeError, match="is a symlink"):
        claude_native_bridge._start_http_ingress(bridge_dir, "test-token", notifications)


@pytest.mark.usefixtures("_no_ambient_bridge_network")
def test_http_ingress_advertises_absolute_socket_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, _short_harness_socket_root: Path
) -> None:
    """A relative, not-yet-created socket root is created and advertised absolute.

    ``OMNIGENT_HARNESS_TMP_PARENT=.tmp/oa`` is a documented shape: nested under a
    parent that may not exist yet, and relative to whatever directory
    ``serve-mcp`` starts in. The runner reads ``server.json`` from its own working
    directory, so the advertised path has to be absolute to resolve there.
    """
    relative_root = os.path.relpath(_short_harness_socket_root / "nested" / "oa")
    assert not os.path.isabs(relative_root)
    assert not (_short_harness_socket_root / "nested").exists()
    monkeypatch.setenv("OMNIGENT_HARNESS_TMP_PARENT", relative_root)
    bridge_dir = prepare_bridge_dir("conv_ingress_abs", workspace=tmp_path)
    notifications: queue.Queue[dict[str, object] | None] = queue.Queue()
    httpd = claude_native_bridge._start_http_ingress(bridge_dir, "test-token", notifications)
    try:
        info = json.loads(
            (bridge_dir / claude_native_bridge._SERVER_FILE).read_text(encoding="utf-8")
        )
        assert Path(info["socket"]) == Path(os.path.abspath(relative_root)) / (
            f"mcp-{os.getpid()}.sock"
        )
        elsewhere = tmp_path / "a" / "b" / "c" / "d"
        elsewhere.mkdir(parents=True)
        monkeypatch.chdir(elsewhere)
        assert not Path(relative_root).exists()
        post_tools_changed(bridge_dir, timeout_s=5.0)
        assert notifications.get(timeout=5.0)["method"] == "notifications/tools/list_changed"
    finally:
        httpd.shutdown()
        httpd.server_close()


def _raw_unix_http_status(socket_path: Path, request: bytes) -> bytes:
    """Send one pre-framed HTTP request over a Unix socket and return the status line."""
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as sock:
        sock.settimeout(5)
        sock.connect(str(socket_path))
        sock.sendall(request)
        return sock.recv(4096).split(b"\r\n", 1)[0]


@pytest.mark.usefixtures("_no_ambient_bridge_network", "_short_harness_socket_root")
def test_http_ingress_authenticates_before_draining_a_bounded_body(tmp_path: Path) -> None:
    """A bad token is refused before any body is read, and an oversized body is refused.

    ``Content-Length`` is caller-controlled, so the drain that keeps the real
    client off EPIPE must not become a way to occupy the server with bytes.
    """
    bridge_dir = prepare_bridge_dir("conv_ingress_auth", workspace=tmp_path)
    notifications: queue.Queue[dict[str, object] | None] = queue.Queue()
    httpd = claude_native_bridge._start_http_ingress(bridge_dir, "test-token", notifications)
    try:
        socket_path = Path(
            json.loads(
                (bridge_dir / claude_native_bridge._SERVER_FILE).read_text(encoding="utf-8")
            )["socket"]
        )
        # Declare a body but withhold it: a handler that drained before
        # authenticating would block here instead of answering 401.
        unauthorized_headers_only = (
            b"POST /tools-changed HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer wrong\r\n"
            b"Content-Length: 2\r\n\r\n"
        )
        assert (
            _raw_unix_http_status(socket_path, unauthorized_headers_only)
            == b"HTTP/1.0 401 Unauthorized"
        )
        oversized_body = b"x" * (claude_native_bridge._TOOLS_CHANGED_BODY_MAX_BYTES + 1)
        oversized = (
            b"POST /tools-changed HTTP/1.1\r\nHost: x\r\nAuthorization: Bearer test-token\r\n"
            + f"Content-Length: {len(oversized_body)}\r\n\r\n".encode()
            + oversized_body
        )
        assert _raw_unix_http_status(socket_path, oversized) == (
            b"HTTP/1.0 413 Request Entity Too Large"
        )
        assert notifications.empty()
    finally:
        httpd.shutdown()
        httpd.server_close()


def test_approval_wait_marker_tracks_a_parked_permission_hook(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    A touched marker reads fresh, a stale one does not, and clearing removes it.

    The idle pane reaper spares a native pane only while this marker is fresh,
    so a marker that reads stale mid-wait reproduces the wedge where a reaped
    pane strands its approval card unanswerable.
    """
    monkeypatch.setattr("omnigent.harnesses.claude_native.bridge._TRUSTED_PARENT", tmp_path)
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._BRIDGE_ROOT_PARENT", tmp_path / "omnigent-test"
    )
    monkeypatch.setattr(
        "omnigent.harnesses.claude_native.bridge._APPROVAL_WAIT_ROOT",
        tmp_path / "omnigent-test" / "approval-parent" / "approval-waits",
    )

    assert not claude_native_bridge.approval_wait_is_fresh("conv_wait")

    marker = claude_native_bridge.approval_wait_marker_path("conv_wait")
    marker.parent.mkdir(parents=True, exist_ok=True)
    claude_native_bridge.touch_approval_wait_marker(marker)
    assert marker.exists()
    assert claude_native_bridge.approval_wait_is_fresh("conv_wait")
    # One session's parked prompt must not spare another session's pane.
    assert not claude_native_bridge.approval_wait_is_fresh("conv_other")

    # Each hook owns its own marker, so one finishing (parallel tool calls each
    # raising a permission request) leaves the other's evidence.
    sibling = marker.with_name(marker.name.replace(f".{os.getpid()}.", f".{os.getpid() + 1}."))
    assert sibling != marker
    claude_native_bridge.touch_approval_wait_marker(sibling)
    claude_native_bridge.clear_approval_wait_marker(marker)
    assert not marker.exists()
    assert claude_native_bridge.approval_wait_is_fresh("conv_wait")

    # A stale marker (a hook killed mid-wait) reads idle and is pruned.
    stale = time.time() - claude_native_bridge.APPROVAL_WAIT_MARKER_TTL_S - 1
    os.utime(sibling, (stale, stale))
    assert not claude_native_bridge.approval_wait_is_fresh("conv_wait")
    assert not sibling.exists()

    # The hook clears on exit, so clearing an absent marker must not raise.
    claude_native_bridge.clear_approval_wait_marker(marker)

    # A hook subprocess derives the root from the bridge dir it was handed,
    # which must land on the same path the runner-side reaper checks.
    bridge_dir = tmp_path / "omnigent-test" / "approval-parent" / "abc123"
    assert (
        claude_native_bridge.approval_wait_marker_path("conv_wait", bridge_dir=bridge_dir)
        == marker
    )


def test_dead_approval_wait_owner_does_not_hold_input(tmp_path: Path, monkeypatch) -> None:
    """A killed hook must not leave its prompt holding input for the full TTL."""
    from omnigent.native.owner_claim import current_boot_id, current_pid_namespace

    if current_pid_namespace() is None or (
        sys.platform.startswith("linux") and current_boot_id() is None
    ):
        pytest.skip("qualified process identity is unavailable")
    bridge_dir = tmp_path / "claude-native" / "session-bridge"
    (bridge_dir.parent / "approval-waits").mkdir(parents=True)
    script = """
import os, sys
from pathlib import Path
from omnigent.harnesses.claude_native.bridge import (
    approval_wait_marker_path, hold_approval_wait_marker,
)
marker = approval_wait_marker_path('conv_test', bridge_dir=Path(sys.argv[1]))
with hold_approval_wait_marker(marker):
    print(marker, flush=True)
    os._exit(0)
"""
    run = subprocess.run(
        [sys.executable, "-I", "-c", script, str(bridge_dir)],
        capture_output=True,
        text=True,
        timeout=10,
        check=True,
    )
    marker = Path(run.stdout.strip())
    assert marker.exists()
    assert not claude_native_bridge.approval_wait_is_fresh("conv_test", bridge_dir=bridge_dir)
    assert marker.exists(), "a reader must not unlink a marker a newer owner may reuse"
    live_marker = claude_native_bridge.approval_wait_marker_path(
        "conv_test", bridge_dir=bridge_dir
    )
    with claude_native_bridge.hold_approval_wait_marker(live_marker):
        assert claude_native_bridge.fresh_approval_wait_markers(
            "conv_test", bridge_dir=bridge_dir
        ) == [live_marker.name]
    # A recycled PID is indistinguishable from the original alive owner here.
    monkeypatch.setattr("omnigent.inner._proc.process_alive", lambda _pid: True)
    assert claude_native_bridge.approval_wait_is_fresh("conv_test", bridge_dir=bridge_dir)


def test_approval_wait_owner_claims_fail_closed(tmp_path: Path, monkeypatch) -> None:
    """Keep unknown, other-namespace and live or reused owners as pending."""
    from omnigent.native.owner_claim import current_pid_namespace, write_owner_claim

    own_namespace = current_pid_namespace()
    bridge_dir = tmp_path / "claude-native" / "session-bridge"
    (bridge_dir.parent / "approval-waits").mkdir(parents=True)
    marker = claude_native_bridge.approval_wait_marker_path("conv_test", bridge_dir=bridge_dir)
    marker.touch()
    assert claude_native_bridge.approval_wait_is_fresh("conv_test", bridge_dir=bridge_dir)

    # A same-namespace PID that still exists, including a reused PID, is conservative.
    write_owner_claim(marker.parent, filename=marker.name)
    assert claude_native_bridge.approval_wait_is_fresh("conv_test", bridge_dir=bridge_dir)
    monkeypatch.setattr("omnigent.inner._proc.process_alive", lambda _pid: False)
    monkeypatch.setattr("omnigent.native.owner_claim.current_pid_namespace", lambda: "other")
    assert claude_native_bridge.approval_wait_is_fresh("conv_test", bridge_dir=bridge_dir)
    monkeypatch.setattr("omnigent.native.owner_claim.current_pid_namespace", lambda: None)
    assert claude_native_bridge.approval_wait_is_fresh("conv_test", bridge_dir=bridge_dir)
    monkeypatch.setattr("omnigent.native.owner_claim.current_pid_namespace", lambda: own_namespace)
    monkeypatch.setattr("omnigent.native.owner_claim.current_boot_id", lambda: "other-boot")
    assert claude_native_bridge.approval_wait_is_fresh("conv_test", bridge_dir=bridge_dir)


def test_hold_approval_wait_marker_refreshes_until_released(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    The held marker is re-touched on a timer and gone once the block exits.

    A direct server holds one POST for the whole wait, so a marker touched
    only at the start of the attempt read stale after the TTL and the reaper
    killed the parked pane an hour later.
    """
    monkeypatch.setattr(claude_native_bridge, "APPROVAL_WAIT_MARKER_REFRESH_S", 0.02)
    touches: list[Path] = []
    real_touch = claude_native_bridge.touch_approval_wait_marker

    def _counting_touch(marker: Path) -> None:
        """
        Record a touch, then perform it.

        :param marker: Marker path being touched.
        :returns: None.
        """
        touches.append(marker)
        real_touch(marker)

    monkeypatch.setattr(claude_native_bridge, "touch_approval_wait_marker", _counting_touch)
    marker = tmp_path / "approval-waits" / "digest.1234.wait"
    marker.parent.mkdir()

    with claude_native_bridge.hold_approval_wait_marker(marker):
        assert marker.exists(), "touched before the block starts"
        deadline = time.monotonic() + 5.0
        while len(touches) < 3 and time.monotonic() < deadline:
            time.sleep(0.01)
        assert len(touches) >= 3, "the refresher must keep touching while the block runs"
    assert not marker.exists()
    settled = len(touches)
    time.sleep(0.1)
    assert len(touches) == settled, "the refresher must stop when the block exits"


@pytest.mark.parametrize(
    ("policy", "local_override", "failure", "cleanup_fails"),
    [
        ("latest", False, None, False),
        ("manual", True, RuntimeError("delivery failed"), False),
        ("latest", True, claude_native_bridge.ClaudeInjectionCancelled("cancelled"), False),
        ("latest", False, RuntimeError("delivery failed"), True),
    ],
)
def test_usable_composer_height_restores_size_after_delivery(
    monkeypatch: pytest.MonkeyPatch,
    policy: str,
    local_override: bool,
    failure: RuntimeError | None,
    cleanup_fails: bool,
) -> None:
    """Success, errors and cancellation release the temporary sizing override."""
    metadata = f"120 7 {policy}\n" + (f"{policy}\n" if local_override else "")
    run = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 0, stdout=metadata),
            subprocess.CompletedProcess([], 0),
            OSError("restore failed") if cleanup_fails else subprocess.CompletedProcess([], 0),
        ]
    )
    monkeypatch.setattr("subprocess.run", run)
    cancelled = threading.Event()
    with claude_native_bridge.cancellable_injection(cancelled):
        try:
            with claude_native_bridge._usable_composer_height("/tmp/sock", "main") as grew:
                assert grew
                if isinstance(failure, claude_native_bridge.ClaudeInjectionCancelled):
                    cancelled.set()
                if failure is not None:
                    raise failure
        except RuntimeError as actual:
            assert actual is failure
        else:
            assert failure is None
        assert claude_native_bridge._INJECTION_CANCEL_EVENT.get() is cancelled

    assert run.call_args_list[1].args[0][3:] == ["resize-window", "-t", "main", "-y", "24"]
    restore_policy = (
        ["set-option", "-w", "-t", "main", "window-size", policy]
        if local_override
        else ["set-option", "-wu", "-t", "main", "window-size"]
    )
    assert run.call_args_list[2].args[0][3:] == [
        "resize-window",
        "-t",
        "main",
        "-x",
        "120",
        "-y",
        "7",
        ";",
        *restore_policy,
    ]


@pytest.mark.parametrize(
    "metadata",
    [
        subprocess.CompletedProcess([], 0, stdout="120 24 latest\n"),
        subprocess.CompletedProcess([], 0, stdout="120 40 manual\nmanual\n"),
        subprocess.CompletedProcess([], 0, stdout="\n"),
        subprocess.CompletedProcess([], 1, stdout="120 7 latest\n"),
        subprocess.TimeoutExpired("tmux", timeout=1),
    ],
)
def test_usable_composer_height_leaves_normal_or_unknown_size_untouched(
    monkeypatch: pytest.MonkeyPatch,
    metadata: subprocess.CompletedProcess[str] | subprocess.TimeoutExpired,
) -> None:
    run = Mock(side_effect=[metadata])
    monkeypatch.setattr("subprocess.run", run)
    with claude_native_bridge._usable_composer_height("/tmp/sock", "main") as grew:
        assert not grew
    assert run.call_count == 1


def test_usable_composer_height_does_not_deliver_after_resize_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = Mock(
        side_effect=[
            subprocess.CompletedProcess([], 0, stdout="120 7 latest\n"),
            subprocess.TimeoutExpired("tmux", timeout=1),
            subprocess.CompletedProcess([], 0),
        ]
    )
    monkeypatch.setattr("subprocess.run", run)
    with pytest.raises(RuntimeError, match="tmux command timed out"):
        with claude_native_bridge._usable_composer_height("/tmp/sock", "main"):
            pytest.fail("delivery continued after a failed resize")
    assert run.call_count == 3, "restore even if the timed-out resize may have taken effect"


@pytest.mark.asyncio
async def test_scheduled_delete_keeps_claude_native_consent(db_uri, tmp_path):
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore
    from tests._helpers.automation_review import automation_delete_task

    approved = False
    tool = "sys_scheduled_task_delete"
    tasks = SqlAlchemyScheduledTaskStore(db_uri)

    class ApprovalServer(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            body = json.dumps(
                {
                    "hookSpecificOutput": {
                        "hookEventName": "PermissionRequest",
                        "decision": {"behavior": "allow" if approved else "deny"},
                    }
                }
            ).encode()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *_args):
            pass

    task = automation_delete_task(db_uri)
    arguments = {"scheduled_task_id": task.id}

    async def executor(name, arguments):
        return {"deleted": tasks.delete(arguments["scheduled_task_id"])}

    bridge_dir = prepare_bridge_dir(task.session_id, workspace=tmp_path)
    relay = start_tool_relay(
        bridge_dir=bridge_dir,
        tools=[{"name": tool}],
        tool_executor=executor,
        loop=asyncio.get_running_loop(),
        session_id=task.session_id,
    )
    server = ThreadingHTTPServer(("127.0.0.1", 0), ApprovalServer)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        settings = _load_invocation_settings(
            augment_claude_args(
                (),
                bridge_dir=bridge_dir,
                ap_server_url=f"http://127.0.0.1:{server.server_port}",
            )
        )
        assert not any(
            tool in entry.get("matcher", "") for entry in settings["hooks"]["PreToolUse"]
        )
        assert f"mcp__omnigent__{tool}" not in settings.get("permissions", {}).get("allow", [])
        permission_command = settings["hooks"]["PermissionRequest"][0]["hooks"][0]["command"]
        payload = {
            "hook_event_name": "PermissionRequest",
            "tool_name": f"mcp__omnigent__{tool}",
            "tool_input": arguments,
            "permission_mode": "default",
        }
        call_command = claude_native_bridge._relay_hook_command(bridge_dir, "/tool", "exit 1")
        for approved in (False, True):
            output = json.loads(await _run_shell_hook(permission_command, payload))
            decision = output["hookSpecificOutput"]["decision"]["behavior"]
            if decision == "allow":
                result = json.loads(
                    await _run_shell_hook(
                        call_command,
                        {
                            "name": tool,
                            "arguments": arguments,
                        },
                    )
                )
                assert json.loads(result["content"][0]["text"]) == {"deleted": True}
            else:
                assert decision == "deny"
            assert tasks.get(task.id) == (None if approved else task)
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
        relay.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("approved", [True, False])
async def test_relay_approval_outlives_execution_and_http_timeouts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, approved: bool
) -> None:
    """The real HTTP relay stays pending until its own approval is answered."""
    from omnigent.runner import pending_approvals

    monkeypatch.setattr(claude_native_bridge, "_TOOL_CALL_TIMEOUT_S", budget(0.15))
    monkeypatch.setattr(claude_native_bridge, "_TOOL_RELAY_POST_TIMEOUT_S", budget(0.25))
    monkeypatch.setattr(claude_native_bridge, "_TOOL_RELAY_HEARTBEAT_S", 0.02, raising=False)
    bridge_dir = prepare_bridge_dir("conv_approval_timeout", workspace=tmp_path)
    waiting, finished = asyncio.Event(), asyncio.Event()
    effects: list[str] = []

    async def executor(name: str, arguments: dict[str, object]) -> object:
        waiting.set()
        try:
            allowed = await pending_approvals.wait_for_user_approval(
                elicitation_id="elicit_relay_timeout",
                conversation_id="conv_approval_timeout",
                publish_event=lambda *_: None,
                timeout_seconds=5,
            )
            if allowed:
                effects.append(name)
            return {"approved": allowed}
        finally:
            finished.set()

    relay = start_tool_relay(
        bridge_dir=bridge_dir,
        tools=[{"name": "sys_scheduled_task_create"}],
        tool_executor=executor,
        loop=asyncio.get_running_loop(),
    )
    call = asyncio.create_task(
        asyncio.to_thread(
            claude_native_bridge._call_relay_tool,
            bridge_dir,
            "sys_scheduled_task_create",
            {},
        )
    )
    try:
        await asyncio.wait_for(waiting.wait(), 2)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(call), budget(0.4))
        assert effects == []
        assert pending_approvals.has_pending("conv_approval_timeout")
        assert pending_approvals.resolve("elicit_relay_timeout", approved)
        result = await asyncio.wait_for(call, 2)
        assert not result.get("isError")
        assert json.loads(result["content"][0]["text"]) == {"approved": approved}
        assert effects == (["sys_scheduled_task_create"] if approved else [])
        assert not pending_approvals.has_pending("conv_approval_timeout")
    finally:
        pending_approvals.resolve("elicit_relay_timeout", False)
        await asyncio.wait_for(finished.wait(), 2)
        await asyncio.wait_for(call, 2)
        relay.close()


@pytest.mark.asyncio
async def test_relay_approval_does_not_extend_another_calls_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A parked create cannot keep an unrelated stuck shell call alive."""
    from omnigent.runner import pending_approvals

    monkeypatch.setattr(claude_native_bridge, "_TOOL_CALL_TIMEOUT_S", 0.15)
    waiting, shell_cancelled = asyncio.Event(), asyncio.Event()

    async def executor(name, arguments):
        if name == "sys_scheduled_task_create":
            waiting.set()
            return {
                "approved": await pending_approvals.wait_for_user_approval(
                    elicitation_id="elicit_concurrent",
                    conversation_id="conv_concurrent",
                    publish_event=lambda *_: None,
                    timeout_seconds=3,
                )
            }
        try:
            await asyncio.Future()
        finally:
            shell_cancelled.set()

    loop = asyncio.get_running_loop()
    approval = asyncio.create_task(
        asyncio.to_thread(
            claude_native_bridge._run_relay_tool, executor, loop, "sys_scheduled_task_create", {}
        )
    )
    try:
        await asyncio.wait_for(waiting.wait(), 1)
        result = await asyncio.wait_for(
            asyncio.to_thread(
                claude_native_bridge._run_relay_tool, executor, loop, "sys_os_shell", {}
            ),
            1,
        )
        assert result["isError"]
        assert "active work" in result["content"][0]["text"]
        await asyncio.wait_for(shell_cancelled.wait(), 1)
        assert not approval.done()
        assert pending_approvals.resolve("elicit_concurrent", False)
        assert not (await asyncio.wait_for(approval, 1)).get("isError")
    finally:
        pending_approvals.resolve("elicit_concurrent", False)
        await asyncio.wait_for(approval, 1)


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["expiry", "approved_then_stuck", "callback_timeout"])
async def test_relay_reports_approval_expiry_and_execution_outcomes(
    monkeypatch: pytest.MonkeyPatch, outcome: str
) -> None:
    """Approval expiry denies; after approval a timed-out write stays uncertain."""
    from omnigent.runner import pending_approvals

    monkeypatch.setattr(claude_native_bridge, "_TOOL_CALL_TIMEOUT_S", 0.05)
    waiting, finished = asyncio.Event(), asyncio.Event()
    effects: list[str] = []
    events: list[dict] = []

    async def executor(name, arguments):
        try:
            if outcome == "callback_timeout":
                raise TimeoutError()
            waiting.set()
            approved = await pending_approvals.wait_for_user_approval(
                elicitation_id="elicit_outcome",
                conversation_id="conv_outcome",
                publish_event=lambda _, event: events.append(event),
                timeout_seconds=0.2,
            )
            if approved:
                effects.append("saved")
                await asyncio.Future()
            return {"approved": approved}
        finally:
            finished.set()

    call = asyncio.create_task(
        asyncio.to_thread(
            claude_native_bridge._run_relay_tool,
            executor,
            asyncio.get_running_loop(),
            "sys_scheduled_task_update",
            {},
        )
    )
    if outcome == "approved_then_stuck":
        await asyncio.wait_for(waiting.wait(), 1)
        assert pending_approvals.resolve("elicit_outcome", True)
    result = await asyncio.wait_for(call, 2)
    await asyncio.wait_for(finished.wait(), 1)
    if outcome == "expiry":
        assert not result.get("isError")
        assert json.loads(result["content"][0]["text"]) == {"approved": False}
        assert events[-1]["reason"] == "unanswered"
    else:
        error = json.loads(result["content"][0]["text"])["error"]
        assert result["isError"]
        assert "unknown" in error
        assert ("TimeoutError" if outcome == "callback_timeout" else "timed out") in error
    assert effects == (["saved"] if outcome == "approved_then_stuck" else [])
    assert not pending_approvals.has_pending("conv_outcome")


@pytest.mark.asyncio
@pytest.mark.parametrize("stop", ["notification", "eof", "relay_close"])
async def test_relay_mcp_cancellation_releases_pending_approval(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, subprocess_bridge_root: Path, stop: str
) -> None:
    """A real stdio bridge releases the approval when its caller cancels or leaves."""
    from omnigent.runner import pending_approvals

    monkeypatch.setattr(
        claude_native_bridge, "_TRUSTED_PARENT", subprocess_bridge_root.parent.parent
    )
    monkeypatch.setattr(claude_native_bridge, "_BRIDGE_ROOT", subprocess_bridge_root)
    monkeypatch.setattr(claude_native_bridge, "_TOOL_RELAY_HEARTBEAT_S", 0.02)
    bridge_dir = prepare_bridge_dir("conv_cancel_relay", workspace=tmp_path)
    waiting, finished = asyncio.Event(), asyncio.Event()
    effects: list[str] = []
    events: list[dict] = []

    async def executor(name, arguments):
        waiting.set()
        try:
            if await pending_approvals.wait_for_user_approval(
                elicitation_id="elicit_cancel_relay",
                conversation_id="conv_cancel_relay",
                publish_event=lambda _, event: events.append(event),
                timeout_seconds=10,
            ):
                effects.append("saved")
            return {}
        finally:
            finished.set()

    relay = start_tool_relay(
        bridge_dir=bridge_dir,
        tools=[{"name": "sys_scheduled_task_create"}],
        tool_executor=executor,
        loop=asyncio.get_running_loop(),
    )
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "omnigent.harnesses.claude_native.bridge",
            "serve-mcp",
            "--bridge-dir",
            str(bridge_dir),
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert proc.stdin is not None
        write_json_line(
            proc.stdin,
            {
                "jsonrpc": "2.0",
                "id": 51,
                "method": "tools/call",
                "params": {"name": "sys_scheduled_task_create", "arguments": {}},
            },
        )
        await asyncio.wait_for(waiting.wait(), 8)
        if stop == "notification":
            write_json_line(
                proc.stdin,
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": {"requestId": 51},
                },
            )
        elif stop == "eof":
            proc.stdin.close()
        else:
            relay.close()
        await asyncio.wait_for(finished.wait(), 3)
        assert effects == []
        assert events[-1]["reason"] == "unanswered"
        assert not pending_approvals.has_pending("conv_cancel_relay")
        assert not pending_approvals.resolve("elicit_cancel_relay", True)
        if stop == "notification":
            assert proc.stdout is not None
            cancelled_result = await asyncio.to_thread(read_json_line, proc.stdout, timeout_s=3)
            assert cancelled_result["id"] == 51
            assert cancelled_result["result"]["isError"]
            write_json_line(proc.stdin, {"jsonrpc": "2.0", "id": 52, "method": "ping"})
            ping_result = await asyncio.to_thread(read_json_line, proc.stdout, timeout_s=3)
            assert ping_result == {"jsonrpc": "2.0", "id": 52, "result": {}}
    finally:
        pending_approvals.resolve("elicit_cancel_relay", False)
        if stop != "relay_close":
            relay.close()
        terminate_process(proc, timeout_s=5)


def _serve_relay_on_high_descriptors(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    """Serve each relay connection on a descriptor above select's 1023 limit.

    :returns: The descriptors served, appended as connections arrive.
    """
    fcntl = pytest.importorskip("fcntl")
    resource = pytest.importorskip("resource")
    if resource.getrlimit(resource.RLIMIT_NOFILE)[0] <= 1024:
        pytest.skip("requires an available descriptor above 1023")
    original_get_request = ThreadingHTTPServer.get_request
    descriptors: list[int] = []

    def high_descriptor_request(server):
        connection, address = original_get_request(server)
        try:
            descriptor = fcntl.fcntl(connection, fcntl.F_DUPFD, 1024)
        finally:
            connection.close()
        descriptors.append(descriptor)
        return socket.socket(fileno=descriptor), address

    monkeypatch.setattr(ThreadingHTTPServer, "get_request", high_descriptor_request)
    return descriptors


@pytest.mark.asyncio
async def test_relay_keeps_high_descriptor_connections_alive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A valid connection above select's fd limit stays pending and completes."""
    descriptors = _serve_relay_on_high_descriptors(monkeypatch)
    started, release, cancelled = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def executor(name, arguments):
        started.set()
        try:
            await release.wait()
            return {"completed": True}
        except asyncio.CancelledError:
            cancelled.set()
            raise

    bridge_dir = prepare_bridge_dir("conv_high_descriptor", workspace=tmp_path)
    relay = start_tool_relay(
        bridge_dir=bridge_dir,
        tools=[{"name": "sys_custom"}],
        tool_executor=executor,
        loop=asyncio.get_running_loop(),
    )
    call = asyncio.create_task(
        asyncio.to_thread(claude_native_bridge._call_relay_tool, bridge_dir, "sys_custom", {})
    )
    try:
        await asyncio.wait_for(started.wait(), 2)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(call), 0.15)
        assert descriptors and descriptors[0] >= 1024
        assert not cancelled.is_set()
        release.set()
        result = await asyncio.wait_for(call, 2)
        assert not result.get("isError")
        assert json.loads(result["content"][0]["text"]) == {"completed": True}
    finally:
        release.set()
        await asyncio.wait_for(call, 2)
        relay.close()


@pytest.mark.asyncio
async def test_policy_evaluate_relay_waits_on_a_high_descriptor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A ``/policies/evaluate`` wait above select's fd limit stays pending and completes."""
    descriptors = _serve_relay_on_high_descriptors(monkeypatch)
    started, release = asyncio.Event(), asyncio.Event()
    verdict = {"result": "POLICY_ACTION_ALLOW"}
    verdict_body = json.dumps(verdict).encode()

    class HeldClient:
        async def post(self, url, json):
            started.set()
            await release.wait()
            return SimpleNamespace(
                status_code=200,
                content=verdict_body,
                headers={"Content-Type": "application/json"},
            )

    relay, bridge_dir = _hook_relay(tmp_path, monkeypatch, HeldClient())
    call = asyncio.create_task(
        asyncio.to_thread(
            _relay_request_raw, bridge_dir, "/policies/evaluate", {"elicitation_id": "held"}
        )
    )
    try:
        await asyncio.wait_for(started.wait(), 5)
        with pytest.raises(TimeoutError):
            await asyncio.wait_for(asyncio.shield(call), 0.15)
        assert descriptors and descriptors[0] >= 1024
        release.set()
        assert json.loads(await asyncio.wait_for(call, 5)) == verdict
    finally:
        release.set()
        relay.close()


def test_read_tmux_target_reads_back_a_written_advertisement(tmp_path: Path) -> None:
    """A written advertisement reads back with both fields; a missing one reads as None."""
    bridge_dir = tmp_path / "bridge"
    assert claude_native_bridge.read_tmux_target(bridge_dir) is None
    write_tmux_target(
        bridge_dir,
        socket_path=tmp_path / "tmux.sock",
        tmux_target="main",
    )
    assert claude_native_bridge.read_tmux_target(bridge_dir) == {
        "socket_path": str(tmp_path / "tmux.sock"),
        "tmux_target": "main",
    }


def test_read_tmux_target_rejects_invalid_payloads(tmp_path: Path) -> None:
    """Malformed or field-less tmux.json is not a usable advertisement."""
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    tmux_file = bridge_dir / "tmux.json"
    tmux_file.write_text("not json", encoding="utf-8")
    assert claude_native_bridge.read_tmux_target(bridge_dir) is None
    tmux_file.write_text(json.dumps({"socket_path": "/tmp/x.sock"}), encoding="utf-8")
    assert claude_native_bridge.read_tmux_target(bridge_dir) is None
    tmux_file.write_text(json.dumps({"socket_path": 1, "tmux_target": "main"}), encoding="utf-8")
    assert claude_native_bridge.read_tmux_target(bridge_dir) is None


# The switch matrix, plus strict alone and strict beside an active disable.
_HOOK_CASES = [
    *((active, saved, False) for active in (None, [], ["claude"]) for saved in (False, True)),
    (None, False, True),
    (["claude"], True, True),
]


@pytest.mark.parametrize(
    ("active", "saved", "strict", "deferred", "skills_filter"),
    [
        *((active, saved, strict, False, "all") for active, saved, strict in _HOOK_CASES),
        (None, False, False, True, "all"),
        (["claude"], True, False, True, "all"),
        (None, False, True, True, "all"),
        (["claude"], True, True, True, "all"),
        (None, False, True, False, "none"),
        (None, False, True, True, "none"),
    ],
)
def test_disabled_mcp_settings_launch_hook(
    tmp_path, monkeypatch, active, saved, strict, deferred, skills_filter
):
    """Saved disables and strict policy reach the invocation settings.

    A deferred launch reads inherited settings for the launch cwd and environment
    passed later, not for the workspace and this process's environment.
    """
    from tests._helpers.mcp_disabled_servers import (
        isolate_claude_settings,
        launch_activation,
        write_mcp_inheritance,
    )

    active = launch_activation(active)

    from unittest.mock import patch

    from omnigent.mcp_disabled_servers import ServerKey, apply_claude_settings, set_disabled

    monkeypatch.setenv("OMNIGENT_CONFIG_HOME", str(tmp_path / "config"))
    workspace = isolate_claude_settings(monkeypatch, tmp_path / "claude")
    launch_cwd = tmp_path / "launch"
    for path, name in (
        (workspace / ".claude/settings.json", "inherited"),
        (launch_cwd / "launch-config/settings.json", "launch_inherited"),
    ):
        path.parent.mkdir(parents=True)
        path.write_text(json.dumps({"allowedMcpServers": [{"serverName": name}]}))
    bridge_dir = tmp_path / "bridge"
    bridge_dir.mkdir()
    original_args = augment_claude_args(
        ("--model", "test-model"),
        bridge_dir=bridge_dir,
        workspace=workspace,
        skills_filter=skills_filter,
    )
    settings_path = Path(original_args[original_args.index("--settings") + 1])
    original = settings_path.read_bytes()
    if saved:
        set_disabled(ServerKey("claude", "fixture"), True)
    if strict:
        write_mcp_inheritance({"inherit": False})
    with patch(
        "omnigent.mcp_disabled_servers.apply_claude_settings", wraps=apply_claude_settings
    ) as hook:
        args = augment_claude_args(
            ("--model", "test-model"),
            bridge_dir=bridge_dir,
            active_harnesses=active,
            workspace=workspace,
            defer_inherited_mcp_discovery=deferred,
            skills_filter=skills_filter,
        )
        if deferred:
            launch_env = {"CLAUDE_CONFIG_DIR": "launch-config"}
            apply_claude_launch_mcp_policy(
                bridge_dir,
                cwd=launch_cwd,
                env=launch_env,
                active_harnesses=active,
                claude_args=args,
            )
    assert hook.call_args_list[0].kwargs == {
        "executor": "claude-native",
        "active_harnesses": active,
        "cwd": workspace,
        "env": None,
        "discover_inherited": not deferred,
        "setting_sources": [] if skills_filter == "none" else None,
        "claude_args": ("--model", "test-model"),
    }
    if deferred:
        assert hook.call_args_list[1].kwargs == {
            "executor": "claude-native",
            "active_harnesses": active,
            "cwd": launch_cwd,
            "env": launch_env,
            "discover_inherited": True,
            "setting_sources": [] if skills_filter == "none" else None,
            "claude_args": args,
        }
    assert hook.call_count == 1 + deferred
    assert args == original_args
    expected = json.loads(original)
    denied = [{"serverName": "fixture"}] if active and saved else []
    if strict and skills_filter != "none":
        denied.append({"serverName": "launch_inherited" if deferred else "inherited"})
    if denied:
        expected["deniedMcpServers"] = denied
    if strict:
        expected["allowedMcpServers"] = [{"serverName": "omnigent"}]
    if (active and saved) or strict:
        assert json.loads(settings_path.read_bytes()) == expected
    else:
        assert settings_path.read_bytes() == original


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_a_read_only_pinned_tmpdir_still_allocates_bridges_elsewhere(tmp_path: Path) -> None:
    """A runner whose ``TMPDIR`` exists but can't be written keeps tempfile's fallback."""
    pinned = tmp_path / "read-only-tmp"
    pinned.mkdir()
    pinned.chmod(0o500)
    probe = (
        "from omnigent.harnesses.claude_native import bridge\n"
        "print(bridge._TRUSTED_PARENT)\n"
        "print(bridge.prepare_acp_mcp_bridge_dir())\n"
    )
    try:
        completed = subprocess.run(
            [sys.executable, "-c", probe],
            env={**os.environ, "TMPDIR": str(pinned)},
            capture_output=True,
            text=True,
            timeout=60,
            check=True,
        )
    finally:
        pinned.chmod(0o700)
    trusted_parent, bridge_dir = map(Path, completed.stdout.split())
    assert trusted_parent != pinned
    assert bridge_dir.is_relative_to(trusted_parent) and bridge_dir.is_dir()
    shutil.rmtree(bridge_dir, ignore_errors=True)


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_a_sandboxed_helper_accepts_the_bridge_under_its_read_only_pinned_tmpdir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A sandboxed relay may only read the ``TMPDIR`` its entry pins, so tempfile falls
    back elsewhere; the runner's bridge under that pinned root must still validate."""
    from omnigent._platform import stable_user_id
    from omnigent.harnesses.claude_native import bridge

    pinned = tmp_path / "runner-tmp"
    bridge_dir = pinned / f"omnigent-{stable_user_id()}" / "acp-mcp" / "abc123"
    bridge_dir.mkdir(parents=True, mode=0o700)
    for directory in (bridge_dir.parent, bridge_dir.parent.parent):
        directory.chmod(0o700)
    monkeypatch.setattr(bridge, "_TRUSTED_PARENT", tmp_path / "sandbox-scratch")
    monkeypatch.setattr(bridge, "_BRIDGE_ROOT", tmp_path / "sandbox-scratch" / "claude-native")
    with pytest.raises(RuntimeError, match="not under an allowed bridge root"):
        bridge._trusted_parent_for_bridge_dir(bridge_dir)

    monkeypatch.setenv("TMPDIR", f"{pinned}/")
    pinned.chmod(0o500)
    try:
        assert bridge._trusted_parent_for_bridge_dir(bridge_dir) == pinned
        bridge._ensure_secure_dir(bridge_dir)
        # Only the uid-scoped tree under it counts, not the whole pinned root.
        with pytest.raises(RuntimeError, match="not under an allowed bridge root"):
            bridge._trusted_parent_for_bridge_dir(pinned / "elsewhere")
    finally:
        pinned.chmod(0o700)


@pytest.mark.parametrize(
    "record",
    [
        {"claude_session_id": "", "cost_usd": 1.0, "restored": None},
        {"claude_session_id": "sid", "cost_usd": 0, "restored": None},
        {"claude_session_id": "sid", "cost_usd": float("nan"), "restored": None},
        {"claude_session_id": "sid", "cost_usd": 10**400, "restored": None},
        {"claude_session_id": "sid", "cost_usd": True, "restored": None},
        {"claude_session_id": "sid", "cost_usd": "1.0", "restored": None},
        {"claude_session_id": "sid", "cost_usd": 1.0, "restored": "yes"},
        ["sid", 1.0],
    ],
    ids=[
        "no-session",
        "zero",
        "nan",
        "overflow",
        "bool",
        "string",
        "bad-decision",
        "not-an-object",
    ],
)
def test_read_resume_cost_baseline_ignores_a_malformed_record(
    tmp_path: Path, record: object
) -> None:
    """A malformed record seeds nothing rather than a wrong cost."""
    (tmp_path / "resume_cost_baseline.json").write_text(json.dumps(record), encoding="utf-8")

    assert claude_native_bridge.read_resume_cost_baseline(tmp_path) is None


@pytest.mark.parametrize(
    ("name", "arguments", "expected"),
    [
        ("sys_os_shell", {"command": "ls"}, None),
        ("sys_os_shell", {"timeout": 900}, 900.0),
        ("sys_os_shell", {"timeout": True}, None),
        ("sys_os_shell", {"timeout": "900"}, None),
        ("sys_os_shell", {"timeout": 10**400}, claude_native_bridge._TOOL_CALL_MAX_TIMEOUT_S),
        ("sys_os_shell", {"timeout": -(10**400)}, 0.0),
        ("slow__wait", {"timeout": 900}, None),
    ],
)
def test_shell_timeout_reads_only_a_shell_command_timeout(
    name: str, arguments: dict[str, object], expected: float | None
) -> None:
    """Only ``sys_os_shell`` defines a ``timeout`` argument as its own time limit."""
    assert claude_native_bridge._shell_timeout_s(name, arguments) == expected


@pytest.mark.asyncio
async def test_budget_follows_requested_timeout(monkeypatch: pytest.MonkeyPatch) -> None:
    """A call that asks for a longer timeout outlives the default budget, but not its own."""
    monkeypatch.setattr(claude_native_bridge, "_TOOL_CALL_TIMEOUT_S", 0.05)
    monkeypatch.setattr(claude_native_bridge, "_TOOL_CALL_MAX_TIMEOUT_S", 1.0)
    monkeypatch.setattr(claude_native_bridge, "_TOOL_CALL_TIMEOUT_MARGIN_S", 0.0)

    async def executor(name: str, arguments: dict[str, object]) -> object:
        if name == "slow__wait":
            cover_tool_call_deadline(0.5)
        await asyncio.sleep(0.2)
        return {"ok": True}

    loop = asyncio.get_running_loop()
    default = await asyncio.to_thread(
        claude_native_bridge._run_relay_tool, executor, loop, "sys_os_shell", {}
    )
    extended = await asyncio.to_thread(
        claude_native_bridge._run_relay_tool, executor, loop, "sys_os_shell", {"timeout": 0.5}
    )
    covered = await asyncio.to_thread(
        claude_native_bridge._run_relay_tool, executor, loop, "slow__wait", {}
    )
    outlived = await asyncio.to_thread(
        claude_native_bridge._run_relay_tool, executor, loop, "sys_os_shell", {"timeout": 0.08}
    )

    assert default["isError"]
    assert "timed out after 0.05s" in json.loads(default["content"][0]["text"])["error"]
    assert "timed out after 0.08s" in json.loads(outlived["content"][0]["text"])["error"]
    assert not extended.get("isError")
    assert not covered.get("isError")


# ── Sandboxed transcript root ─────────────────────────────────────────────────
# A sandboxed session's own transcript folder is held in runner memory; every host
# read of a child-reported transcript path stays inside it.

_ASSISTANT_LINE = (
    json.dumps(
        {
            "type": "assistant",
            "uuid": "assistant-1",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "secret"}]},
        }
    )
    + "\n"
)


def _sandboxed_bridge(tmp_path: Path, *, sandboxed: bool = True) -> tuple[Path, Path, Path]:
    """A prepared bridge dir, its session's project folder, and a file outside it."""
    projects = tmp_path / "projects"
    root = projects / "-workspace"
    root.mkdir(parents=True)
    outside = tmp_path / "outside" / "secret.jsonl"
    outside.parent.mkdir()
    outside.write_text(_ASSISTANT_LINE, encoding="utf-8")
    bridge_dir = claude_native_bridge.prepare_bridge_dir(
        "conv_sandboxed",
        workspace=tmp_path / "workspace",
        sandboxed_transcript_root=root if sandboxed else None,
    )
    if sandboxed:
        # The pinned root the host uses, equal to the folder created above.
        pinned = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
        assert pinned == root
        root = pinned
    return bridge_dir, root, outside


def _start_session(bridge_dir: Path, transcript_path: Path) -> None:
    record_hook_event(
        bridge_dir,
        {
            "hook_event_name": "SessionStart",
            "session_id": "session-1",
            "transcript_path": str(transcript_path),
        },
    )


def _read_items(path: Path, root: Path | None) -> list[Any]:
    return read_transcript_items_from_offset(
        path, 0, start_line=0, agent_name="claude-native-ui", transcript_root=root
    ).items


def _forget_transcript_roots(monkeypatch: pytest.MonkeyPatch) -> None:
    """Start from empty memory, as another host process such as the executor does."""
    for name in (
        "_SANDBOXED_TRANSCRIPT_ROOTS",
        "_TRANSCRIPT_ROOT_RECORDS",
    ):
        monkeypatch.setattr(claude_native_bridge, name, {})
    monkeypatch.setattr(claude_native_bridge, "_TRANSCRIPT_ROOT_RECORD_FOLDERS", set())


def _worktree_move_hook_entries(settings: dict[str, Any]) -> list[dict[str, Any]]:
    return [
        entry
        for entry in settings["hooks"].get("PreToolUse", [])
        if entry.get("matcher") == "EnterWorktree|ExitWorktree"
    ]


@pytest.mark.parametrize("sandboxed", [True, False], ids=["sandboxed", "unsandboxed"])
def test_sandboxed_bridge_refuses_worktree_moves_before_the_tool_runs(
    tmp_path: Path, sandboxed: bool
) -> None:
    # A worktree move would strand forwarding, so a sandboxed session is denied before it moves.
    bridge_dir, _root, _outside = _sandboxed_bridge(tmp_path, sandboxed=sandboxed)

    entries = _worktree_move_hook_entries(claude_native_bridge.build_hook_settings(bridge_dir))

    if not sandboxed:
        assert entries == []
        return
    assert len(entries) == 1
    assert entries[0]["onFailure"] == "block"
    result = subprocess.run(
        ["sh", "-c", entries[0]["hooks"][0]["command"]],
        capture_output=True,
        text=True,
    )
    # Exit 2 blocks the tool even if the JSON decision were not read.
    assert result.returncode == 2
    assert "Worktree moves aren't available in sandboxed sessions yet." in result.stderr
    decision = json.loads(result.stdout)["hookSpecificOutput"]
    assert decision["hookEventName"] == "PreToolUse"
    assert decision["permissionDecision"] == "deny"
    assert (
        "Worktree moves aren't available in sandboxed sessions yet."
        in (decision["permissionDecisionReason"])
    )


@pytest.mark.parametrize(
    "path_kind",
    ["outside", "another-project", "final-symlink", "ancestor-symlink", "dot-dot", "cold-record"],
)
def test_sandboxed_bridge_refuses_a_transcript_outside_its_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, path_kind: str
) -> None:
    bridge_dir, root, outside = _sandboxed_bridge(tmp_path)
    path = outside
    if path_kind == "another-project":
        path = root.parent / "-other-workspace" / "other-session.jsonl"
        path.parent.mkdir()
        path.write_text(_ASSISTANT_LINE, encoding="utf-8")
    elif path_kind == "final-symlink":
        path = root / "session-1.jsonl"
        path.symlink_to(outside)
    elif path_kind == "ancestor-symlink":
        (root / "session-1").symlink_to(outside.parent, target_is_directory=True)
        path = root / "session-1" / outside.name
    elif path_kind == "dot-dot":
        subagents = root / "session-1" / "subagents"
        (subagents / "agent-..").mkdir(parents=True)
        # A tampered sub-agent id of "../../../../../outside/secret" names this file.
        path = subagents / "agent-.." / ".." / ".." / ".." / ".." / ".." / "outside" / outside.name
    elif path_kind == "cold-record":
        # Another process starts with empty memory and loads the pinned root from its record.
        _forget_transcript_roots(monkeypatch)
        pinned, root = root, claude_native_bridge.sandboxed_transcript_root(bridge_dir)
        assert root == pinned
    # The path reaches the outside transcript, but neither a hook's report nor a read takes it.
    assert path.read_text(encoding="utf-8") == _ASSISTANT_LINE
    _start_session(bridge_dir, path)
    assert read_transcript_path(bridge_dir) is None
    assert _read_items(path, root) == []
    inside = root / "session-2.jsonl"
    inside.write_text(_ASSISTANT_LINE, encoding="utf-8")
    _start_session(bridge_dir, inside)
    assert read_transcript_path(bridge_dir) == inside
    assert [item.item_type for item in _read_items(inside, root)] == ["message"]


def test_sandboxed_bridge_drops_a_crafted_hooks_jsonl_transcript_path(tmp_path: Path) -> None:
    bridge_dir, _root, outside = _sandboxed_bridge(tmp_path)
    envelope = {
        "recorded_at": 1.0,
        "payload": {
            "hook_event_name": "SessionStart",
            "source": "clear",
            "session_id": "session-2",
            "transcript_path": str(outside),
        },
    }
    (bridge_dir / "hooks.jsonl").write_text(json.dumps(envelope) + "\n", encoding="utf-8")

    result = read_hook_events_from_offset(bridge_dir, 0, start_event_count=0)

    assert [record.event_name for record in result.records] == ["SessionStart"]
    assert result.records[0].transcript_path is None


def test_sandboxed_bridge_stays_confined_when_its_bridge_files_are_replaced(
    tmp_path: Path,
) -> None:
    bridge_dir, _root, outside = _sandboxed_bridge(tmp_path)
    # Everything the session could reach in its bridge folder, removed or rewritten.
    for child in bridge_dir.iterdir():
        if child.is_file():
            child.unlink()
    (bridge_dir / "bridge.json").write_text(json.dumps({"token": "forged"}), encoding="utf-8")

    _start_session(bridge_dir, outside)

    assert read_transcript_path(bridge_dir) is None


# Two turns, then a prompt continuing from the first reply, as a ``/rewind`` leaves them.
_REWOUND_TRANSCRIPT = "".join(
    json.dumps({"type": kind, "uuid": uuid, "parentUuid": parent, "message": message}) + "\n"
    for kind, uuid, parent, message in (
        ("user", "p1", None, {"role": "user", "content": "first"}),
        (
            "assistant",
            "a1",
            "p1",
            {"role": "assistant", "content": [{"type": "text", "text": "x"}]},
        ),
        ("user", "p2", "a1", {"role": "user", "content": "second"}),
        (
            "assistant",
            "a2",
            "p2",
            {"role": "assistant", "content": [{"type": "text", "text": "y"}]},
        ),
        ("user", "p3", "a1", {"role": "user", "content": "second, reworded"}),
    )
)


@pytest.mark.parametrize(
    "reader",
    ["cursor-fingerprint", "poll-snapshot", "rewind-examined-end", "rewind-branched-prompt"],
)
def test_sandboxed_transcript_readers_do_not_read_through_a_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    from omnigent.harnesses.claude_native import forwarder, rewind

    _bridge_dir, root, outside = _sandboxed_bridge(tmp_path)
    outside.write_text(_REWOUND_TRANSCRIPT, encoding="utf-8")
    link = root / "session-1.jsonl"
    link.symlink_to(outside)
    # Each reader, and what it returns when its read is refused.
    readers: dict[str, tuple[Callable[[Path | None], object], object]] = {
        "cursor-fingerprint": (
            lambda root: forwarder._jsonl_cursor_fingerprint(link, 10, transcript_root=root),
            None,
        ),
        "poll-snapshot": (
            lambda root: forwarder._poll_snapshot(tmp_path / "hooks.jsonl", link, root)[1],
            0,
        ),
        # An end past the scan window makes the check read for a record boundary.
        "rewind-examined-end": (
            lambda root: rewind.examined_end(
                link, cursor=0, end=rewind._TAIL_SCAN_BYTES + 1, transcript_root=root
            ),
            0,
        ),
        "rewind-branched-prompt": (
            lambda root: rewind.find_branched_prompt(
                link,
                cursor=0,
                end=len(_REWOUND_TRANSCRIPT),
                agent_name="claude-native-ui",
                transcript_root=root,
            ),
            None,
        ),
    }
    read, refused = readers[reader]
    assert read(None) != refused
    if reader == "rewind-branched-prompt":
        real_stat = os.stat

        def stat_then_swap(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
            # A size taken by path sees the link's target, then a rewound transcript in its place.
            status = real_stat(path, *args, **kwargs)
            if os.fspath(path) == os.fspath(link) and os.path.islink(link):
                link.unlink()
                link.write_text(_REWOUND_TRANSCRIPT, encoding="utf-8")
            return status

        monkeypatch.setattr(os, "stat", stat_then_swap)

    assert read(root) == refused


@pytest.mark.parametrize(
    "reader", ["subagent-resolve-key", "cost-cache", "pending-settle", "resume-prefix"]
)
def test_sandboxed_transcript_stats_take_no_size_through_a_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader: str
) -> None:
    from omnigent.harnesses.claude_native import forwarder
    from omnigent.runner.native import orchestration

    _bridge_dir, root, outside = _sandboxed_bridge(tmp_path)
    outside.write_text(_REWOUND_TRANSCRIPT, encoding="utf-8")
    transcript = root / "session-1" / "subagents" / "agent-a1.jsonl"
    transcript.parent.mkdir(parents=True)
    inside_size = len(_ASSISTANT_LINE.encode())
    real_stat = os.stat

    def stat_through_a_swap(path: Any, *args: Any, **kwargs: Any) -> os.stat_result:
        # A stat by path finds the transcript linked to the larger outside file.
        if os.fspath(path) == os.fspath(transcript) and not os.path.islink(transcript):
            transcript.unlink()
            transcript.symlink_to(outside)
        return real_stat(path, *args, **kwargs)

    def cost_cache_size(root: Path | None) -> int:
        cache: dict[Path, Any] = {}
        forwarder._transcript_cost_size_cached(
            transcript, include_sidechains=True, cache=cache, transcript_root=root
        )
        return cache[transcript].size

    def settles(root: Path | None) -> bool:
        dedupe = forwarder._ForwardDedupeState()
        dedupe.pending_settled_response_id = "resp_a"
        return forwarder._promote_pending_settle(
            dedupe, [], transcript_path=transcript, byte_offset=inside_size, transcript_root=root
        )

    # Each reader, what it takes from the transcript itself, and what it takes through the link.
    readers: dict[str, tuple[Callable[[Path | None], object], object, object]] = {
        "subagent-resolve-key": (
            lambda root: forwarder._file_change_key(transcript, root)[1],
            inside_size,
            len(_REWOUND_TRANSCRIPT),
        ),
        "cost-cache": (cost_cache_size, inside_size, len(_REWOUND_TRANSCRIPT)),
        "pending-settle": (settles, True, False),
        "resume-prefix": (
            lambda root: orchestration._measured_prefix_bytes(transcript, root),
            inside_size,
            len(_REWOUND_TRANSCRIPT),
        ),
    }
    read, confined, followed = readers[reader]
    monkeypatch.setattr(os, "stat", stat_through_a_swap)
    for transcript_root, expected in ((root, confined), (None, followed)):
        transcript.unlink(missing_ok=True)
        transcript.write_text(_ASSISTANT_LINE, encoding="utf-8")
        assert read(transcript_root) == expected


@pytest.mark.timeout(30, method="signal")
@pytest.mark.parametrize("swap", ["fifo", "outside-symlink"])
def test_sandboxed_mcp_command_poll_reads_nothing_outside_its_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, swap: str
) -> None:
    from omnigent.harnesses.claude_native import mcp_controls

    bridge_dir, root, outside = _sandboxed_bridge(tmp_path)
    transcript = root / "session-1.jsonl"
    transcript.write_text(_ASSISTANT_LINE, encoding="utf-8")
    _start_session(bridge_dir, transcript)
    # Outside, past the transcript's length, a reply the command would accept.
    command = "<command-name>/mcp</command-name><command-args>disable docs</command-args>"
    stdout = "<local-command-stdout>from outside</local-command-stdout>"
    outside.write_text(
        _ASSISTANT_LINE
        + json.dumps({"type": "user", "message": {"role": "user", "content": command}})
        + "\n"
        + json.dumps({"type": "user", "message": {"role": "user", "content": stdout}})
        + "\n",
        encoding="utf-8",
    )

    def swap_then_type(_bridge_dir: Path, **_kwargs: Any) -> None:
        # The poll found the transcript and its size before this swap.
        transcript.unlink()
        if swap == "fifo":
            os.mkfifo(transcript)
        else:
            transcript.symlink_to(outside)

    monkeypatch.setattr(mcp_controls, "inject_slash_command", swap_then_type)
    monkeypatch.setattr(mcp_controls, "_RESULT_POLL_S", 0.01)
    with pytest.raises(mcp_controls.McpCommandUnconfirmed):
        mcp_controls.run_mcp_command(
            bridge_dir, "disable", "docs", reply_timeout_s=0.2, ready_timeout_s=1.0
        )


@pytest.mark.parametrize("fault", ["deleted", "replaced-by-a-file", "unreadable"])
def test_sandboxed_read_logs_once_when_its_root_becomes_unusable(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, fault: str
) -> None:
    if fault == "unreadable" and os.geteuid() == 0:
        pytest.skip("root reads a folder whatever its mode")
    _bridge_dir, root, _outside = _sandboxed_bridge(tmp_path)
    transcript = root / "session-1.jsonl"
    transcript.write_text(_ASSISTANT_LINE, encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger=claude_native_bridge.__name__):
        # A transcript not written yet, under a usable root, is not a stale root.
        assert _read_items(root / "not-yet-written.jsonl", root) == []
        if fault == "unreadable":
            root.chmod(0)
        else:
            shutil.rmtree(root)
            if fault == "replaced-by-a-file":
                Path(root).write_text("", encoding="utf-8")
        try:
            assert _read_items(transcript, root) == []
            assert _read_items(transcript, root) == []
        finally:
            if fault == "unreadable":
                root.chmod(0o700)
    warnings = [record for record in caplog.records if "transcript root" in record.getMessage()]
    assert len(warnings) == 1


@pytest.mark.timeout(30, method="signal")
@pytest.mark.parametrize("swap", ["fifo", "outside-symlink"])
def test_sandboxed_submit_check_reads_nothing_swapped_in_after_capture(
    tmp_path: Path, swap: str
) -> None:
    from omnigent.harnesses.claude_native import submit_verification

    _bridge_dir, root, outside = _sandboxed_bridge(tmp_path)
    transcript = root / "session-1.jsonl"
    transcript.write_text(_ASSISTANT_LINE, encoding="utf-8")
    boundary = submit_verification.capture_submit_boundary(transcript, "session-1", root)
    assert boundary is not None
    # Outside, the captured prefix and then a fresh record the check would take.
    outside.write_text(_ASSISTANT_LINE * 2, encoding="utf-8")
    transcript.unlink()
    if swap == "fifo":
        os.mkfifo(transcript)
    else:
        transcript.symlink_to(outside)

    assert submit_verification.read_fresh_submit_records(boundary) == []


def test_unsandboxed_bridge_reads_reported_transcripts_as_before(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir, _root, outside = _sandboxed_bridge(tmp_path, sandboxed=False)
    _start_session(bridge_dir, outside)
    # Another host process starts with empty memory and finds no record either.
    _forget_transcript_roots(monkeypatch)

    assert claude_native_bridge.sandboxed_transcript_root(bridge_dir) is None
    assert read_transcript_path(bridge_dir) == outside
    result = read_transcript_items_from_offset(
        outside, 0, start_line=0, agent_name="claude-native-ui"
    )
    assert [item.item_type for item in result.items] == ["message"]


@pytest.mark.parametrize(
    ("sandboxed", "resolution"),
    [
        pytest.param(False, "runner-refresh", id="runner-refresh-ordinary"),
        pytest.param(True, "refresh", id="refresh-sandboxed"),
        pytest.param(True, "runner-refresh", id="runner-refresh-sandboxed"),
        pytest.param(True, "restart", id="restart-sandboxed"),
    ],
)
def test_missing_transcript_root_record_preserves_launch_confinement(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    sandboxed: bool,
    resolution: str,
) -> None:
    from omnigent.harnesses.claude_native import rewind

    bridge_dir, root, outside = _sandboxed_bridge(tmp_path, sandboxed=sandboxed)
    transcript = root / "session-1.jsonl" if sandboxed else outside
    transcript.write_text(_REWOUND_TRANSCRIPT, encoding="utf-8")
    _start_session(bridge_dir, transcript)

    def branched_prompt(transcript_root: Path | None) -> object:
        return rewind.find_branched_prompt(
            transcript,
            cursor=0,
            end=len(_REWOUND_TRANSCRIPT),
            agent_name="claude-native-ui",
            transcript_root=transcript_root,
        )

    if resolution != "runner-refresh":
        _forget_transcript_roots(monkeypatch)
    with claude_native_bridge.transcript_read_cycle(bridge_dir):
        found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
        assert read_transcript_path(bridge_dir) == transcript
        assert [item.item_type for item in _read_items(transcript, found)] == ["message"] * 5
        assert branched_prompt(found) is not None

    claude_native_bridge._transcript_root_record(bridge_dir).unlink(missing_ok=True)
    if sandboxed:
        claude_native_bridge.record_hook_event(
            bridge_dir,
            {
                "hook_event_name": "SessionStart",
                "session_id": "session-1",
                "transcript_path": str(outside),
            },
            check_transcript_root=False,
        )
    if resolution == "restart":
        _forget_transcript_roots(monkeypatch)

    with claude_native_bridge.transcript_read_cycle(bridge_dir):
        found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
        if sandboxed:
            assert found is not None
            assert read_transcript_path(bridge_dir) is None
            assert _read_items(transcript, found) == []
            assert _read_items(outside, found) == []
            assert branched_prompt(found) is None
        else:
            assert found is None
            assert read_transcript_path(bridge_dir) == transcript
            assert [item.item_type for item in _read_items(transcript, found)] == ["message"] * 5
            assert branched_prompt(found) is not None


@pytest.mark.parametrize("reader", ["lookup", "cycle"])
@pytest.mark.parametrize("launch", ["current", "legacy", "lost-pin"])
def test_ordinary_memory_cannot_bypass_a_reused_sandbox_bridge(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    reader: str,
    launch: str,
) -> None:
    bridge_dir, root, outside = _sandboxed_bridge(tmp_path, sandboxed=False)
    _start_session(bridge_dir, outside)
    assert claude_native_bridge.sandboxed_transcript_root(bridge_dir) is None

    # Another runner has separate memory but reuses the same durable bridge key.
    with monkeypatch.context() as writer:
        _forget_transcript_roots(writer)
        replacement = claude_native_bridge.prepare_bridge_dir(
            "conv_replacement",
            bridge_id="conv_sandboxed",
            workspace=tmp_path / "workspace",
            sandboxed_transcript_root=root,
        )
        assert replacement == bridge_dir
        claude_native_bridge.record_hook_event(
            bridge_dir,
            {
                "hook_event_name": "SessionStart",
                "session_id": "session-1",
                "transcript_path": str(outside),
            },
            check_transcript_root=False,
        )
        if launch == "legacy":
            claude_native_bridge._sandboxed_transcript_marker(bridge_dir).unlink()
        elif launch == "lost-pin":
            claude_native_bridge._transcript_root_record(bridge_dir).unlink()

    with (
        claude_native_bridge.transcript_read_cycle(bridge_dir)
        if reader == "cycle"
        else nullcontext()
    ):
        found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
        assert found is not None
        assert read_transcript_path(bridge_dir) is None
        assert _read_items(outside, found) == []


@pytest.mark.parametrize("store", ["absent", "other-session"])
def test_ordinary_cycles_probe_metadata_without_caching_a_miss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, store: str
) -> None:
    bridge_dir, root, outside = _sandboxed_bridge(tmp_path, sandboxed=False)
    if store == "other-session":
        claude_native_bridge.set_sandboxed_transcript_root(bridge_dir.parent / "other", root)
    records = claude_native_bridge._transcript_root_record(bridge_dir).parent
    lstat_calls: list[Path] = []
    original_lstat = os.lstat

    def counted_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        if Path(path).is_relative_to(records):
            lstat_calls.append(Path(path))
        return original_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", counted_lstat)
    expected_probes = [1, 1, 1] if store == "absent" else [3, 2, 2]
    for expected in expected_probes:
        lstat_calls.clear()
        with claude_native_bridge.transcript_read_cycle(bridge_dir):
            found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
            assert found is None
            assert [item.item_type for item in _read_items(outside, found)] == ["message"]
            assert claude_native_bridge.sandboxed_transcript_root(bridge_dir) is None
        assert len(lstat_calls) == expected, lstat_calls


@pytest.mark.parametrize("reader", ["lookup", "cycle"])
@pytest.mark.parametrize("observer", ["prepared", "cold"])
@pytest.mark.parametrize("error", [errno.EACCES, errno.ENOTDIR, errno.EIO])
def test_ordinary_marker_lookup_errors_refuse_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader: str, observer: str, error: int
) -> None:
    bridge_dir, _root, outside = _sandboxed_bridge(tmp_path, sandboxed=False)
    if observer == "cold":
        _forget_transcript_roots(monkeypatch)
    marker = claude_native_bridge._sandboxed_transcript_marker(bridge_dir)
    marker.parent.parent.mkdir(mode=0o700)
    original_lstat = os.lstat

    def unavailable_marker(path: Any, *args: Any, **kwargs: Any) -> Any:
        if path == marker:
            raise OSError(error, "marker lookup unavailable")
        return original_lstat(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(os, "lstat", unavailable_marker)
        with (
            claude_native_bridge.transcript_read_cycle(bridge_dir)
            if reader == "cycle"
            else nullcontext()
        ):
            found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
            assert found is not None
            assert _read_items(outside, found) == []

    with claude_native_bridge.transcript_read_cycle(bridge_dir):
        found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
        assert found is None
        assert [item.item_type for item in _read_items(outside, found)] == ["message"]
    assert claude_native_bridge.sandboxed_transcript_root(bridge_dir) is None


@pytest.mark.parametrize("reader", ["lookup", "cycle"])
@pytest.mark.parametrize("evidence", ["marker", "pinned", "pending"])
def test_observed_sandbox_evidence_survives_metadata_loss(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reader: str, evidence: str
) -> None:
    bridge_dir, root, outside = _sandboxed_bridge(tmp_path, sandboxed=False)
    claude_native_bridge.set_sandboxed_transcript_root(
        bridge_dir, claude_native_bridge.REFUSE_TRANSCRIPT_READS if evidence == "pending" else root
    )
    record = claude_native_bridge._transcript_root_record(bridge_dir)
    marker = claude_native_bridge._sandboxed_transcript_marker(bridge_dir)
    if evidence == "marker":
        record.unlink()
    else:
        marker.unlink()
    _forget_transcript_roots(monkeypatch)

    with (
        claude_native_bridge.transcript_read_cycle(bridge_dir)
        if reader == "cycle"
        else nullcontext()
    ):
        found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
        assert found is not None
        assert _read_items(outside, found) == []
        if evidence == "pinned":
            transcript = root / "session-1.jsonl"
            transcript.write_text(_ASSISTANT_LINE, encoding="utf-8")
            assert [item.item_type for item in _read_items(transcript, found)] == ["message"]
    if evidence == "pinned":
        found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
        assert [item.item_type for item in _read_items(transcript, found)] == ["message"]

    record.unlink(missing_ok=True)
    marker.unlink(missing_ok=True)
    with claude_native_bridge.transcript_read_cycle(bridge_dir):
        found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
        assert found is not None
        assert _read_items(outside, found) == []
    assert claude_native_bridge.sandboxed_transcript_root(bridge_dir) is not None


@pytest.mark.parametrize("component", ["pin", "marker"])
@pytest.mark.parametrize("error", [errno.EACCES, errno.ENOTDIR])
def test_ordinary_preparation_cleanup_errors_never_leave_ordinary_permission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, component: str, error: int
) -> None:
    bridge_dir, root, outside = _sandboxed_bridge(tmp_path, sandboxed=False)
    with monkeypatch.context() as writer:
        _forget_transcript_roots(writer)
        claude_native_bridge.set_sandboxed_transcript_root(bridge_dir, root)
    blocked = (
        claude_native_bridge._transcript_root_record(bridge_dir)
        if component == "pin"
        else claude_native_bridge._sandboxed_transcript_marker(bridge_dir)
    )
    original_unlink = Path.unlink

    def unavailable_cleanup(path: Path, *args: Any, **kwargs: Any) -> None:
        if path == blocked:
            raise OSError(error, "metadata cleanup unavailable")
        original_unlink(path, *args, **kwargs)

    with monkeypatch.context() as fault:
        fault.setattr(Path, "unlink", unavailable_cleanup)
        with pytest.raises(OSError) as refused:
            claude_native_bridge.prepare_bridge_dir(
                "conv_sandboxed", workspace=tmp_path / "workspace"
            )
        assert refused.value.errno == error
    found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
    assert found is not None
    assert _read_items(outside, found) == []
    _forget_transcript_roots(monkeypatch)
    assert claude_native_bridge.sandboxed_transcript_root(bridge_dir) is not None


@pytest.mark.parametrize("launch_root", ["pinned", "pending"])
def test_legacy_sandbox_pin_preserves_provenance_across_restart(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, launch_root: str
) -> None:
    bridge_dir, root, outside = _sandboxed_bridge(tmp_path)
    if launch_root == "pending":
        claude_native_bridge.set_sandboxed_transcript_root(
            bridge_dir, claude_native_bridge.REFUSE_TRANSCRIPT_READS
        )
    marker = claude_native_bridge._sandboxed_transcript_marker(bridge_dir)
    marker.unlink()
    _forget_transcript_roots(monkeypatch)

    replace = os.replace

    def unavailable_marker(source: Any, destination: Any) -> None:
        if destination == marker:
            raise OSError(errno.EIO, "marker publication unavailable")
        replace(source, destination)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", unavailable_marker)
        with claude_native_bridge.transcript_read_cycle(bridge_dir):
            found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
            assert found is not None
            assert _read_items(outside, found) == []

    with claude_native_bridge.transcript_read_cycle(bridge_dir):
        found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
        assert found == (
            root if launch_root == "pinned" else claude_native_bridge.REFUSE_TRANSCRIPT_READS
        )
    assert marker.is_file()
    assert marker.stat().st_mode & 0o077 == 0
    assert marker.parent.stat().st_mode & 0o077 == 0
    claude_native_bridge._transcript_root_record(bridge_dir).unlink()
    _forget_transcript_roots(monkeypatch)

    with claude_native_bridge.transcript_read_cycle(bridge_dir):
        found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
        assert found is not None
        assert _read_items(outside, found) == []


@pytest.mark.parametrize("publication", ["marker", "pin"])
def test_sandbox_marker_precedes_pin_publication_and_survives_interruption(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, publication: str
) -> None:
    bridge_dir, root, outside = _sandboxed_bridge(tmp_path, sandboxed=False)
    record = claude_native_bridge._transcript_root_record(bridge_dir)
    marker = claude_native_bridge._sandboxed_transcript_marker(bridge_dir)
    blocked = marker if publication == "marker" else record
    replace = os.replace

    def interrupt_publication(source: Any, destination: Any) -> None:
        if destination == blocked:
            assert marker.is_file() is (publication == "pin")
            assert not record.exists()
            raise OSError(errno.EIO, "publication interrupted")
        replace(source, destination)

    with monkeypatch.context() as fault:
        fault.setattr(os, "replace", interrupt_publication)
        with pytest.raises(OSError, match="publication interrupted"):
            claude_native_bridge.set_sandboxed_transcript_root(bridge_dir, root)

    for _ in range(2):
        with claude_native_bridge.transcript_read_cycle(bridge_dir):
            found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
            assert found is not None
            assert _read_items(outside, found) == []
    if publication == "pin":
        assert marker.is_file()
        _forget_transcript_roots(monkeypatch)
        found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
        assert found is not None
        assert _read_items(outside, found) == []


def test_trusted_bridge_replacement_clears_sandbox_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir, _root, outside = _sandboxed_bridge(tmp_path)
    _forget_transcript_roots(monkeypatch)
    with claude_native_bridge.transcript_read_cycle(bridge_dir):
        assert claude_native_bridge.sandboxed_transcript_root(bridge_dir) is not None

    marker = claude_native_bridge._sandboxed_transcript_marker(bridge_dir)
    shutil.rmtree(bridge_dir)
    assert marker.is_file()
    claude_native_bridge._transcript_root_record(bridge_dir).unlink()
    _forget_transcript_roots(monkeypatch)
    found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
    assert found is not None
    assert _read_items(outside, found) == []

    claude_native_bridge.prepare_bridge_dir(
        "conv_replacement", bridge_id="conv_sandboxed", workspace=tmp_path / "workspace"
    )
    _forget_transcript_roots(monkeypatch)
    assert not claude_native_bridge._sandboxed_transcript_marker(bridge_dir).exists()
    with claude_native_bridge.transcript_read_cycle(bridge_dir):
        assert claude_native_bridge.sandboxed_transcript_root(bridge_dir) is None
        assert [item.item_type for item in _read_items(outside, None)] == ["message"]


@pytest.mark.parametrize("sandboxed", [False, True], ids=["unsandboxed", "sandboxed"])
def test_hook_transcript_root_lookup_requires_sandboxed_launch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, sandboxed: bool
) -> None:
    bridge_dir, _root, outside = _sandboxed_bridge(tmp_path, sandboxed=sandboxed)
    settings = claude_native_bridge.build_hook_settings(bridge_dir)
    command = settings["hooks"]["Stop"][0]["hooks"][0]["command"]
    assert ("--sandboxed-transcripts" in command) is sandboxed
    _forget_transcript_roots(monkeypatch)
    record = claude_native_bridge._transcript_root_record(bridge_dir)
    root_record_calls: list[Path] = []
    original_lstat = os.lstat

    def counted_lstat(path: Any, *args: Any, **kwargs: Any) -> Any:
        if path == record or path == record.parent:
            root_record_calls.append(path)
        return original_lstat(path, *args, **kwargs)

    monkeypatch.setattr(os, "lstat", counted_lstat)
    argv = ["--bridge-dir", str(bridge_dir)]
    if sandboxed:
        argv.append("--sandboxed-transcripts")
    for event in ("SessionStart", "UserPromptSubmit", "Stop"):
        monkeypatch.setattr(
            sys,
            "stdin",
            io.StringIO(
                json.dumps(
                    {
                        "hook_event_name": event,
                        "session_id": "session-1",
                        "transcript_path": str(outside),
                    }
                )
            ),
        )
        assert claude_native_hook.main(argv) == 0
    if sandboxed:
        assert root_record_calls
        assert read_transcript_path(bridge_dir) is None
        # Omitting the child-side signal cannot bypass the host's own record.
        claude_native_hook.record_hook_payload(
            bridge_dir,
            {
                "hook_event_name": "SessionStart",
                "session_id": "session-1",
                "transcript_path": str(outside),
            },
            check_transcript_root=False,
        )
        assert read_transcript_path(bridge_dir) is None
        assert all(
            record.transcript_path is None
            for record in read_hook_events_from_offset(bridge_dir, 0, start_event_count=0).records
        )
    else:
        assert root_record_calls == []


def test_transcript_read_cycle_does_not_keep_a_missing_root_for_the_next_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bridge_dir, root, outside = _sandboxed_bridge(tmp_path, sandboxed=False)
    _start_session(bridge_dir, outside)
    _forget_transcript_roots(monkeypatch)

    with pytest.raises(RuntimeError, match="interrupted cycle"):
        with claude_native_bridge.transcript_read_cycle(bridge_dir):
            assert read_transcript_path(bridge_dir) == outside
            claude_native_bridge.set_sandboxed_transcript_root(bridge_dir, root)
            _forget_transcript_roots(monkeypatch)
            assert claude_native_bridge.sandboxed_transcript_root(bridge_dir) is None
            raise RuntimeError("interrupted cycle")

    with claude_native_bridge.transcript_read_cycle(bridge_dir):
        found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
        assert found == root
        assert read_transcript_path(bridge_dir) is None
        assert _read_items(outside, found) == []


@pytest.mark.parametrize("damage", ["malformed", "denied"])
def test_unreadable_sandboxed_root_record_refuses_every_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str
) -> None:
    bridge_dir, root, _outside = _sandboxed_bridge(tmp_path)
    inside = root / "session-1.jsonl"
    inside.write_text(_ASSISTANT_LINE, encoding="utf-8")
    _forget_transcript_roots(monkeypatch)
    records = bridge_dir.parent / "transcript-roots"
    if damage == "malformed":
        (records / bridge_dir.name).write_text("not json", encoding="utf-8")
    else:
        if os.geteuid() == 0:
            pytest.skip("root ignores folder permissions")
        records.chmod(0)

    try:
        found = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
    finally:
        records.chmod(0o700)

    assert found is not None
    assert _read_items(inside, found) == []


@pytest.mark.skipif(shutil.which("bwrap") is None, reason="needs the bwrap binary")
def test_bwrap_policy_grants_no_path_to_the_transcript_root_records(tmp_path: Path) -> None:
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.inner.sandbox import _get_backend, resolve_sandbox, with_additional_write_roots

    workspace = tmp_path / "workspace"
    private_dir = tmp_path / "terminal"
    workspace.mkdir()
    private_dir.mkdir()
    spec = OSEnvSpec(
        type="caller_process", cwd=str(workspace), sandbox=OSEnvSandboxSpec(type="linux_bwrap")
    )
    policy = with_additional_write_roots(resolve_sandbox(spec, workspace), [private_dir])
    argv = _get_backend("linux_bwrap").wrap_launcher_argv(["/bin/true"], policy, workspace)
    production_records = (
        claude_native_bridge._BRIDGE_ROOT_PARENT / "claude-native" / "transcript-roots"
    )
    guarded = {
        str(production_records),
        *(str(p) for p in production_records.parents if p != Path("/")),
    }

    binds = {
        argv[index + 1]
        for index, arg in enumerate(argv[:-1])
        if arg in ("--bind", "--ro-bind", "--bind-try", "--ro-bind-try")
    }

    assert "--tmpfs" in argv and argv[argv.index("--tmpfs") + 1] == "/tmp"
    assert not binds & guarded


def test_sandboxed_bridge_refuses_a_bridge_folder_inside_its_workspace(tmp_path: Path) -> None:
    root = tmp_path / "projects" / "-workspace"
    root.mkdir(parents=True)

    with pytest.raises(RuntimeError, match="inside the sandboxed workspace"):
        claude_native_bridge.prepare_bridge_dir(
            "conv_inside", workspace=tmp_path, sandboxed_transcript_root=root
        )


@pytest.mark.parametrize(
    "target_folder,hidden_exceptions,allowed",
    [
        pytest.param("real-config", None, True, id="visible"),
        pytest.param(".venv/claude-config", None, True, id="default-hidden-exception"),
        pytest.param(".secrets/claude-config", None, False, id="hidden-refused"),
        pytest.param(".custom/claude-config", [".custom"], True, id="configured-exception"),
        pytest.param(".venv/claude-config", [], False, id="defaults-replaced"),
        pytest.param(".secrets/claude-config", ["*"], True, id="wildcard-exception"),
    ],
)
def test_sandboxed_bridge_reads_through_a_symlinked_config_folder(
    tmp_path: Path, target_folder: str, hidden_exceptions: list[str] | None, allowed: bool
) -> None:
    from omnigent.inner.datamodel import OSEnvSandboxSpec, OSEnvSpec
    from omnigent.inner.sandbox import resolve_sandbox

    policy = resolve_sandbox(
        OSEnvSpec(
            type="caller_process",
            sandbox=OSEnvSandboxSpec(type="linux_bwrap", cwd_allow_hidden=hidden_exceptions),
        ),
        tmp_path,
    )
    real_config = tmp_path / target_folder
    (real_config / "projects" / "-workspace").mkdir(parents=True)
    config = tmp_path / ".claude"
    config.symlink_to(real_config, target_is_directory=True)
    root = config / "projects" / "-workspace"
    # A symlinked folder is an alias only when a write grant authorizes its real target.
    with pytest.raises(RuntimeError, match="write grants"):
        claude_native_bridge.prepare_bridge_dir(
            "conv_linked_config", workspace=tmp_path / "workspace", sandboxed_transcript_root=root
        )
    bridge_dir = claude_native_bridge.prepare_bridge_dir(
        "conv_linked_config", workspace=tmp_path / "workspace"
    )
    if not allowed:
        with pytest.raises(RuntimeError, match="unhidden folder"):
            claude_native_bridge.set_sandboxed_transcript_root(
                bridge_dir,
                root,
                write_roots=[tmp_path],
                allow_hidden=policy.cwd_allow_hidden or [],
            )
        return
    claude_native_bridge.set_sandboxed_transcript_root(
        bridge_dir, root, write_roots=[tmp_path], allow_hidden=policy.cwd_allow_hidden or []
    )
    transcript = root / "session-1.jsonl"
    transcript.write_text(_ASSISTANT_LINE, encoding="utf-8")
    pinned = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
    assert pinned is not None

    _start_session(bridge_dir, transcript)

    assert read_transcript_path(bridge_dir) == transcript
    assert [item.item_type for item in _read_items(transcript, pinned)] == ["message"]


@pytest.mark.parametrize("hazard", ["hidden-folder", "explicit-mask"])
def test_sandboxed_bridge_refuses_a_symlink_into_a_hidden_or_masked_folder(
    tmp_path: Path, hazard: str
) -> None:
    # Explicit masks take precedence even when the hidden-folder policy allows everything.
    workspace = tmp_path / "workspace"
    target_folder = ".secrets" if hazard == "hidden-folder" else ".venv"
    target = workspace / target_folder / "projects" / "-workspace"
    target.mkdir(parents=True)
    root = workspace / "relcfg" / "projects" / "-workspace"
    root.parent.mkdir(parents=True)
    root.symlink_to(target, target_is_directory=True)
    masks = [] if hazard == "hidden-folder" else [workspace / target_folder]
    bridge_dir = claude_native_bridge.prepare_bridge_dir(
        "conv_hidden_target", workspace=tmp_path / "bridge-workspace"
    )

    with pytest.raises(RuntimeError, match="unhidden folder"):
        claude_native_bridge.set_sandboxed_transcript_root(
            bridge_dir,
            root,
            write_roots=[workspace],
            masked_roots=masks,
            allow_hidden=[] if hazard == "hidden-folder" else ["*"],
        )


def test_sandboxed_read_refuses_a_transcript_in_a_hidden_folder_under_its_root(
    tmp_path: Path,
) -> None:
    root = tmp_path / "projects" / "-workspace"
    hidden = root / ".secrets" / "session-1.jsonl"
    hidden.parent.mkdir(parents=True)
    hidden.write_text(_ASSISTANT_LINE, encoding="utf-8")
    bridge_dir = claude_native_bridge.prepare_bridge_dir(
        "conv_hidden_read", workspace=tmp_path / "workspace", sandboxed_transcript_root=root
    )
    pinned = claude_native_bridge.sandboxed_transcript_root(bridge_dir)

    assert claude_native_bridge.contained_transcript_path(hidden, pinned) is None
    with pytest.raises(PermissionError):
        claude_native_bridge.open_transcript(hidden, pinned)


@pytest.mark.parametrize("placement", ["mask-inside-root", "root-inside-mask"])
def test_sandboxed_bridge_refuses_a_root_overlapping_a_masked_folder(
    tmp_path: Path, placement: str
) -> None:
    masked = tmp_path / "masked"
    if placement == "mask-inside-root":
        root = tmp_path / "projects" / "-workspace"
        mask = root / "masked"
    else:
        root = masked / "projects" / "-workspace"
        mask = masked
    root.mkdir(parents=True)
    bridge_dir = claude_native_bridge.prepare_bridge_dir(
        "conv_masked_root", workspace=tmp_path / "workspace"
    )

    with pytest.raises(RuntimeError, match="masked folder"):
        claude_native_bridge.set_sandboxed_transcript_root(bridge_dir, root, masked_roots=[mask])


def test_sandboxed_read_refuses_a_hidden_suffix_once_its_root_alias_is_retargeted(
    tmp_path: Path,
) -> None:
    real_root = tmp_path / "real" / "projects" / "-workspace"
    (real_root / ".hidden").mkdir(parents=True)
    (real_root / ".hidden" / "session-1.jsonl").write_text(_ASSISTANT_LINE, encoding="utf-8")
    (real_root / "visible").mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(real_root, target_is_directory=True)
    bridge_dir = claude_native_bridge.prepare_bridge_dir(
        "conv_retargeted_alias", workspace=tmp_path / "workspace"
    )
    claude_native_bridge.set_sandboxed_transcript_root(
        bridge_dir, alias, write_roots=[tmp_path / "real"]
    )
    pinned = claude_native_bridge.sandboxed_transcript_root(bridge_dir)
    # The alias now leads to a decoy whose .hidden folder shows the visible one.
    decoy = tmp_path / "decoy"
    decoy.mkdir()
    (decoy / ".hidden").symlink_to(real_root / "visible", target_is_directory=True)
    alias.unlink()
    alias.symlink_to(decoy, target_is_directory=True)
    hidden_suffix = alias / ".hidden" / "session-1.jsonl"

    assert claude_native_bridge.contained_transcript_path(hidden_suffix, pinned) is None
    with pytest.raises(PermissionError):
        claude_native_bridge.open_transcript(hidden_suffix, pinned)


@pytest.mark.skipif(not hasattr(os, "O_PATH"), reason="needs search-only traversal")
@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads every folder")
def test_sandboxed_bridge_pins_a_folder_beneath_a_search_only_ancestor(tmp_path: Path) -> None:
    # The ancestor grants its owner search and write, but not read; the pin only traverses it.
    ancestor = tmp_path / "search-only"
    root = ancestor / "projects" / "-workspace"
    root.mkdir(parents=True)
    bridge_dir = claude_native_bridge.prepare_bridge_dir(
        "conv_search_only", workspace=tmp_path / "bridge-workspace"
    )
    ancestor.chmod(0o311)
    try:
        claude_native_bridge.set_sandboxed_transcript_root(bridge_dir, root)

        assert claude_native_bridge.sandboxed_transcript_root(bridge_dir) is not None
    finally:
        ancestor.chmod(0o755)


def test_sandboxed_bridge_refuses_a_root_symlink_planted_before_preparation(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside" / "secret.jsonl"
    outside.parent.mkdir()
    outside.write_text(_ASSISTANT_LINE, encoding="utf-8")
    root = tmp_path / "projects" / "-workspace"
    root.parent.mkdir()
    root.symlink_to(outside.parent, target_is_directory=True)

    with pytest.raises(RuntimeError, match="must be a real directory"):
        claude_native_bridge.prepare_bridge_dir(
            "conv_planted", workspace=tmp_path / "workspace", sandboxed_transcript_root=root
        )

    assert _read_items(root / outside.name, root) == []


def test_sandboxed_read_refuses_a_root_swapped_while_it_is_opened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _bridge_dir, root, outside = _sandboxed_bridge(tmp_path)
    transcript = root / outside.name
    transcript.write_text(_ASSISTANT_LINE, encoding="utf-8")
    real_open = os.open
    swapped: list[str] = []

    def swap_root_then_open(path: Any, flags: int, *args: Any, **kwargs: Any) -> int:
        # After the containment check, the root becomes the outside folder.
        if not swapped and os.fspath(path) == os.path.realpath(root):
            root.rename(tmp_path / "original-root")
            outside.parent.rename(root)
            swapped.append(os.fspath(path))
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(claude_native_bridge.os, "open", swap_root_then_open)

    assert _read_items(transcript, root) == []
    assert swapped


def test_each_sandboxed_session_keeps_its_own_root_pin(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first_bridge, root, outside = _sandboxed_bridge(tmp_path)
    # The first session's root is replaced by a folder holding outside data,
    # then a second session for the same workspace pins the replacement.
    root.rename(tmp_path / "original-root")
    outside.parent.rename(root)
    second_bridge = claude_native_bridge.prepare_bridge_dir(
        "conv_second", workspace=tmp_path / "workspace", sandboxed_transcript_root=root
    )
    transcript = root / outside.name
    first = claude_native_bridge.sandboxed_transcript_root(first_bridge)
    second = claude_native_bridge.sandboxed_transcript_root(second_bridge)
    assert first is not None and second is not None

    assert _read_items(transcript, first) == []
    assert [item.item_type for item in _read_items(transcript, second)] == ["message"]

    # Another process that loads the second record, then the first, keeps both pins.
    _forget_transcript_roots(monkeypatch)
    second = claude_native_bridge.sandboxed_transcript_root(second_bridge)
    first = claude_native_bridge.sandboxed_transcript_root(first_bridge)
    second = claude_native_bridge.sandboxed_transcript_root(second_bridge)
    assert first is not None and second is not None
    assert _read_items(transcript, first) == []
    assert [item.item_type for item in _read_items(transcript, second)] == ["message"]

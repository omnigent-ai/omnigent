"""Shared support for Codex app server tests."""

from __future__ import annotations

import asyncio
import copy
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest

from omnigent.harnesses.codex_native.app_server import (
    CodexAppServerClient,
    CodexNativeAppServer,
)

# Spell out expected approvals; deriving them from the production constant
# would hide an unintended expansion of the approved tool surface.
_PLAIN_TOOL_APPROVALS = {
    name: {"approval_mode": "approve"}
    for name in (
        "sys_session_compact",
        "sys_scheduled_task_create",
        "sys_scheduled_task_update",
        "sys_journal_read",
        "sys_journal_write_plan",
        "sys_journal_write_status",
        "sys_journal_write_note",
        "sys_timer_set",
        "sys_timer_cancel",
        "sys_watch_cancel",
        "sys_reminder_set",
        "sys_workflow_list",
        "sys_workflow_load",
        "sys_workflow_save",
        "sys_workflow_request_input",
        "sys_read_inbox",
        "sys_session_list",
        "sys_session_get_info",
        "sys_session_get_history",
        "sys_scheduled_task_list",
        "sys_list_models",
        "sys_advise_models",
        "sys_agent_list",
        "sys_agent_get",
        "sys_policy_registry",
        "sys_terminal_list",
        "sys_terminal_read",
        "sys_files_list",
        "sys_files_download",
        "sys_user_inbox_list",
        "load_skill",
        "read_skill_file",
        "list_comments",
        "sys_space_list",
        "sys_space_get",
        "sys_space_describe",
        "sys_space_action_list",
        "sys_space_comment_list",
        "sys_space_revision_get",
        "sys_session_rename",
        "sys_scheduled_run_report",
        "sys_session_link_pr",
        "sys_project_update",
        "sys_trigger_subscription_update",
        "sys_cancel_task",
        "sys_cancel_async",
        "sys_user_inbox_post",
        "sys_user_inbox_ask",
        "sys_user_inbox_withdraw",
        "update_comment",
        "ui_open_file",
    )
}


_CWD = "/home/user/repo"


_OUR_COMMAND = (
    "/venv/bin/python -m omnigent.harnesses.codex_native.hook evaluate-policy --bridge-dir /b"
)


_USER_COMMAND = "bash /home/user/.config/llm-cli/hooks/guard.sh"


def _hook(
    key: str,
    command: str,
    trust: str,
    current_hash: str = "sha256:h",
    source: str = "user",
) -> dict[str, Any]:
    """
    Build a ``hooks/list`` hook metadata entry.

    :param key: Hook key, e.g. ``"/b/codex-home/hooks.json:pre_tool_use:0:0"``.
    :param command: Hook command string (used to identify ownership).
    :param trust: Trust status, e.g. ``"untrusted"`` / ``"trusted"``.
    :param current_hash: The hook's content hash, e.g. ``"sha256:h"``.
    :param source: Where Codex reports the hook came from, ``"user"``,
        ``"project"`` or ``"plugin"``.
    :returns: A hook metadata dict shaped like ``hooks/list`` output.
    """
    return {
        "key": key,
        "command": command,
        "trustStatus": trust,
        "currentHash": current_hash,
        "source": source,
    }


@dataclass
class _Req:
    """
    One recorded JSON-RPC request issued to the fake client.

    :param method: RPC method name, e.g. ``"hooks/list"``.
    :param params: RPC params dict.
    """

    method: str
    params: dict[str, Any]


@dataclass
class _FakeCodexClient:
    """
    Fake Codex app-server client scripted for the trust flow.

    Returns the current hook set for ``hooks/list`` and, on
    ``config/batchWrite``, flips a hook to ``trusted`` when the written
    ``trusted_hash`` matches the hook's ``currentHash`` (mirroring codex's
    real trust evaluation). ``flip_on_trust=False`` simulates a hash
    mismatch where trust never takes.

    :param hooks: Initial hook metadata (mutated as trust is written).
    :param flip_on_trust: Whether a matching trusted_hash flips trust.
    :param stall_on_trust: Whether ``config/batchWrite`` commits trust and then
        never answers, as when the response is lost after the write lands.
    :param land_trust_after: When set, ``config/batchWrite`` never answers and its
        write lands only once this event is set, as a slow app-server does.
    :param late_hooks: Hook metadata that is not listed until
        :meth:`reveal_late_hooks`, e.g. a plugin hook that lands after startup.
    :param list_overrides: Responses for the next ``hooks/list`` calls, in order;
        ``None`` lists the current hooks.
    """

    hooks: list[dict[str, Any]]
    flip_on_trust: bool = True
    stall_on_trust: bool = False
    land_trust_after: asyncio.Event | None = None
    late_hooks: list[dict[str, Any]] = field(default_factory=list)
    list_overrides: list[dict[str, Any] | None] = field(default_factory=list)
    requests: list[_Req] = field(default_factory=list)

    _landings: list[asyncio.Task[None]] = field(default_factory=list)

    def _apply_trust(self, written: dict[str, Any]) -> None:
        for hook in self.hooks:
            update = written.get(hook["key"])
            if update and update.get("trusted_hash") == hook["currentHash"]:
                hook["trustStatus"] = "trusted"

    async def _land_late(self, written: dict[str, Any]) -> None:
        assert self.land_trust_after is not None
        await self.land_trust_after.wait()
        self._apply_trust(written)

    def reveal_late_hooks(self) -> None:
        """Make the late hooks listed, as a plugin refresh after startup does."""
        self.hooks.extend(self.late_hooks)
        self.late_hooks = []

    async def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        """
        Handle one scripted RPC request.

        :param method: RPC method, e.g. ``"hooks/list"`` or
            ``"config/batchWrite"``.
        :param params: RPC params.
        :returns: A response envelope matching the real app-server shape.
        """
        self.requests.append(_Req(method=method, params=params))
        if method == "hooks/list":
            override = self.list_overrides.pop(0) if self.list_overrides else None
            if override is not None:
                return override
            # A snapshot: a caller that kept an earlier response must not see later writes.
            return {"result": {"data": [{"cwd": _CWD, "hooks": copy.deepcopy(self.hooks)}]}}
        if method == "config/batchWrite":
            written = params["edits"][0]["value"]
            if self.land_trust_after is not None:
                # The app-server owns the write, so cancelling the caller doesn't stop it.
                self._landings.append(asyncio.create_task(self._land_late(written)))
                await asyncio.Event().wait()
            if self.flip_on_trust:
                self._apply_trust(written)
            if self.stall_on_trust:
                await asyncio.Event().wait()
            return {"result": {"status": "ok"}}
        raise AssertionError(f"unexpected RPC method {method!r}")


def _batchwrite_calls(client: _FakeCodexClient) -> list[_Req]:
    """
    Return the config/batchWrite requests the trust flow issued.

    :param client: The fake client after the flow ran.
    :returns: Recorded batchWrite requests (empty if none issued).
    """
    return [r for r in client.requests if r.method == "config/batchWrite"]


@dataclass
class _FakeStartupClient:
    """Minimal initialized client returned by startup unit-test probes."""

    close_calls: int = 0

    async def close(self) -> None:
        self.close_calls += 1


async def _fake_wait_until_ready(self: CodexNativeAppServer) -> _FakeStartupClient:
    """
    Skip app-server socket probing in startup unit tests.

    :param self: The app-server wrapper under test.
    :returns: Initialized fake client owned by the startup flow.
    """
    return _FakeStartupClient()


async def _fake_trust_policy_hooks(
    self: CodexNativeAppServer, *, client: CodexAppServerClient | None = None
) -> None:
    """
    Skip Codex ``hooks/list`` RPCs in startup unit tests.

    :param self: The app-server wrapper under test.
    :param client: Reused initialized startup client.
    :returns: None.
    """


def _disable_codex_startup_rpc(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Patch Codex startup RPC waits for unit tests.

    :param monkeypatch: Pytest monkeypatch fixture.
    :returns: None.
    """
    monkeypatch.setattr(CodexNativeAppServer, "_wait_until_ready", _fake_wait_until_ready)
    monkeypatch.setattr(CodexNativeAppServer, "_trust_policy_hooks", _fake_trust_policy_hooks)
    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server._start_codex_model_discovery_process",
        AsyncMock(side_effect=OSError("no installed CLI in app-server unit tests")),
    )


def _test_app_server(
    tmp_path: Path,
    codex_home: Path,
    bridge_dir: Path,
    workspace: Path,
    env: dict[str, str] | None = None,
) -> CodexNativeAppServer:
    """
    Build a Codex app-server wrapper for startup unit tests.

    :param tmp_path: Test temp directory, e.g. ``Path("/tmp/test")``.
    :param codex_home: Private Codex home to write.
    :param bridge_dir: Bridge directory for the generated MCP args.
    :param workspace: Working directory for the subprocess.
    :param env: Process env for the app-server, carrying the routing
        signals the session class is read from. ``None`` is a plain session.
    :returns: Configured app-server wrapper.
    """
    return CodexNativeAppServer(
        codex_path=sys.executable,
        socket_path=tmp_path / "codex.sock",
        codex_home=codex_home,
        env=dict(env or {}),
        config_overrides=[],
        cwd=workspace,
        bridge_dir=bridge_dir,
        python_executable="/new/python",
    )


# --- Codex version gate + fail-open startup ---------------------------


def _set_codex_version(
    monkeypatch: pytest.MonkeyPatch, version: tuple[int, int, int] | None
) -> None:
    """
    Stub the codex version probe used by :meth:`start`.

    :param monkeypatch: Pytest monkeypatch fixture.
    :param version: Version tuple to report, e.g. ``(0, 128, 0)``, or
        ``None`` to simulate an unparseable ``codex --version``.
    :returns: None.
    """

    async def _fake_version(_codex_path: str) -> tuple[int, int, int] | None:
        return version

    monkeypatch.setattr(
        "omnigent.harnesses.codex_native.app_server._codex_cli_version", _fake_version
    )

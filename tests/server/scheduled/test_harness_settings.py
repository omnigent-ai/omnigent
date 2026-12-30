"""Permission settings for automations, their sessions, and watcher approval skips."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
import sqlalchemy as sa
import yaml

import omnigent.runtime.agent_cache as agent_cache_module
from omnigent.db.db_models import SqlConversation
from omnigent.db.utils import get_or_create_engine
from omnigent.entities.agent import Agent
from omnigent.errors import OmnigentError
from omnigent.native.permission_modes import PERMISSION_LAUNCH_ARGS
from omnigent.runtime.agent_cache import AgentCache
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, RESERVED_USER_LOCAL
from omnigent.server.feature_flags import Feature
from omnigent.server.routes._sessions.common import _CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY
from omnigent.server.scheduled.harness_settings import (
    MAX_WATCH_APPROVAL_CHAIN_SESSIONS,
    _scheduled_agent_executor,
    automation_session_launch_options,
    creator_session_launch_options,
    forget_unrecorded_legacy_run_session,
    note_unrecorded_legacy_run_session,
    scheduled_task_review,
    session_permission_mode,
    validate_scheduled_permission_mode,
    validate_scheduled_permission_support,
    watcher_approval_skip_allowed,
    worker_scheduled_task_review,
)
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    CREATED_BY_SESSION_LABEL_KEY,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from tests._helpers.import_host_harness import serving_features
from tests._helpers.session import bundle_files

_NULL_HINT = "JSON null (not the string 'null') for the agent default"


class _AgentCache:
    def __init__(self, harness: str, permission_mode: str | None) -> None:
        config: dict[str, str] = {"harness": harness}
        if permission_mode is not None:
            config["permission_mode"] = permission_mode
        self._executor = SimpleNamespace(type=harness, config=config)

    def load(
        self, agent_id: str, bundle_location: str, *, expand_env: bool = False
    ) -> SimpleNamespace:
        return SimpleNamespace(spec=SimpleNamespace(executor=self._executor))


_AGENT = SimpleNamespace(id="ag_1", bundle_location="ag_1/hash", operator_authored=False)


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["claude-sdk", "acp", "cursor"])
async def test_sdk_agent_without_a_spec_mode_can_be_saved(harness: str) -> None:
    """SDK harnesses run in auto when the spec sets no mode."""
    await validate_scheduled_permission_support(
        permission_mode=None, agent=_AGENT, agent_cache=_AgentCache(harness, None)
    )


@pytest.mark.asyncio
async def test_sdk_agent_whose_spec_bypasses_approval_cannot_be_saved() -> None:
    with pytest.raises(OmnigentError, match="bypassPermissions"):
        await validate_scheduled_permission_support(
            permission_mode=None,
            agent=_AGENT,
            agent_cache=_AgentCache("claude-sdk", "bypassPermissions"),
        )


@pytest.mark.asyncio
async def test_a_continued_task_without_a_mode_wakes_the_session_in_its_own() -> None:
    """Continuing a session inherits nothing from the spec: the session keeps its mode."""
    await validate_scheduled_permission_support(
        permission_mode=None,
        agent=_AGENT,
        agent_cache=_AgentCache("claude-sdk", "bypassPermissions"),
        continues_session=True,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("harness", "mode"),
    [("claude-native", "bypassPermissions"), ("codex-native", "full-access")],
)
async def test_explicit_approval_skipping_mode_can_be_saved(harness: str, mode: str) -> None:
    """A mode the task selects itself is shown in its settings, so it may skip approval."""
    await validate_scheduled_permission_support(
        permission_mode=mode, agent=_AGENT, agent_cache=_AgentCache(harness, None)
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("harness", ["claude-sdk", "acp"])
async def test_sdk_agent_rejects_any_mode_and_asks_for_null(harness: str) -> None:
    """SDK agents take their mode from the spec, so the rejection must say to send null."""
    with pytest.raises(OmnigentError) as raised:
        await validate_scheduled_permission_support(
            permission_mode="auto", agent=_AGENT, agent_cache=_AgentCache(harness, None)
        )
    message = str(raised.value)
    assert f"{harness!r} has no automation permission modes" in message
    assert _NULL_HINT in message


@pytest.mark.asyncio
async def test_native_agent_rejection_lists_its_own_modes() -> None:
    with pytest.raises(OmnigentError) as raised:
        await validate_scheduled_permission_support(
            permission_mode="acceptEdits",
            agent=_AGENT,
            agent_cache=_AgentCache("codex-native", None),
        )
    codex_modes = ", ".join(map(repr, PERMISSION_LAUNCH_ARGS["codex-native"]))
    assert f"Use one of {codex_modes}, or {_NULL_HINT}" in str(raised.value)


@pytest.mark.parametrize("mode", ["null", "unknown-permission-mode"])
def test_unknown_mode_rejection_lists_every_vocabulary(mode: str) -> None:
    with pytest.raises(OmnigentError) as raised:
        validate_scheduled_permission_mode(mode)
    message = str(raised.value)
    for harness, modes in PERMISSION_LAUNCH_ARGS.items():
        assert f"{harness}: {', '.join(map(repr, modes))}" in message
    assert message.index(_NULL_HINT) < message.index("claude-sdk") < message.index("claude-native")


_RUN_SESSION = "conv_run"
_KEPT_SESSION = "conv_kept"


class _TaskStore:
    """One task, ``task_1``, whose run is starting or running in ``conv_run``."""

    def __init__(
        self,
        permission_mode: str | None,
        user_id: str | None = "alice",
        *,
        state: str = "active",
        kept_session_id: str | None = None,
        running: dict[str, str] | None = None,
    ) -> None:
        self._task = SimpleNamespace(
            id="task_1",
            user_id=user_id,
            permission_mode=permission_mode,
            state=state,
            session_id=kept_session_id,
            continues_session=kept_session_id is not None,
        )
        # conversation id -> task id of the run running in it
        self._running = {_RUN_SESSION: "task_1"} if running is None else running

    def get(self, scheduled_task_id: str) -> SimpleNamespace | None:
        return self._task if scheduled_task_id == self._task.id else None

    def has_active_run(self, scheduled_task_id: str, conversation_id: str) -> bool:
        return self._running.get(conversation_id) == scheduled_task_id


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("harness", "mode", "expected"),
    [
        (
            "codex-native",
            "approve-for-me",
            (PERMISSION_LAUNCH_ARGS["codex-native"]["approve-for-me"], {}),
        ),
        ("claude-native", "auto", (["--permission-mode", "auto"], {})),
        ("codex-native", "bypass", (None, {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"})),
        ("codex-native", "default", (None, {})),
    ],
)
async def test_session_started_by_an_automation_run_uses_its_mode(
    harness: str, mode: str, expected: tuple[list[str] | None, dict[str, str]]
) -> None:
    options = await automation_session_launch_options(
        _TaskStore(mode),
        "task_1",
        source_session_id=_RUN_SESSION,
        user_id="alice",
        harness=harness,
    )
    assert options == expected


@pytest.mark.asyncio
async def test_continue_automation_kept_session_uses_its_mode() -> None:
    """A continue task's run is finished once its prompt is delivered, so its kept
    session counts without a running run."""
    store = _TaskStore("auto", kept_session_id=_KEPT_SESSION, running={})
    options = await automation_session_launch_options(
        store, "task_1", source_session_id=_KEPT_SESSION, user_id="alice", harness="claude-native"
    )
    assert options == (["--permission-mode", "auto"], {})


@pytest.mark.asyncio
async def test_legacy_fire_session_counts_before_its_run_row_exists() -> None:
    """A legacy fire sends its prompt before writing the run row, so its session is
    noted in between."""
    store = _TaskStore("auto", running={})
    note_unrecorded_legacy_run_session("conv_legacy", "task_1")
    try:
        options = await automation_session_launch_options(
            store,
            "task_1",
            source_session_id="conv_legacy",
            user_id="alice",
            harness="claude-native",
        )
    finally:
        forget_unrecorded_legacy_run_session("conv_legacy")
    assert options == (["--permission-mode", "auto"], {})
    assert (
        await automation_session_launch_options(
            store,
            "task_1",
            source_session_id="conv_legacy",
            user_id="alice",
            harness="claude-native",
        )
        is None
    )


@pytest.mark.asyncio
async def test_single_user_automation_applies_to_the_local_user() -> None:
    """Single-user automations are ownerless, and their callers are ``local``."""
    options = await automation_session_launch_options(
        _TaskStore("auto", user_id=None),
        "task_1",
        source_session_id=_RUN_SESSION,
        user_id=RESERVED_USER_LOCAL,
        harness="claude-native",
    )
    assert options == (["--permission-mode", "auto"], {})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("store", "task_id", "source", "user_id", "harness"),
    [
        pytest.param(None, "task_1", _RUN_SESSION, "alice", "codex-native", id="no-task-store"),
        pytest.param(
            _TaskStore("approve-for-me"),
            None,
            _RUN_SESSION,
            "alice",
            "codex-native",
            id="not-a-run",
        ),
        pytest.param(
            _TaskStore("approve-for-me"),
            "gone",
            _RUN_SESSION,
            "alice",
            "codex-native",
            id="unknown",
        ),
        pytest.param(
            _TaskStore("approve-for-me", state="deleted"),
            "task_1",
            _RUN_SESSION,
            "alice",
            "codex-native",
            id="soft-deleted",
        ),
        pytest.param(
            _TaskStore("approve-for-me"), "task_1", "conv_fork", "alice", "codex-native", id="fork"
        ),
        pytest.param(
            _TaskStore("approve-for-me", running={}),
            "task_1",
            _RUN_SESSION,
            "alice",
            "codex-native",
            id="run-finished",
        ),
        pytest.param(
            _TaskStore("approve-for-me", running={_RUN_SESSION: "task_2"}),
            "task_1",
            _RUN_SESSION,
            "alice",
            "codex-native",
            id="another-task-run",
        ),
        pytest.param(
            _TaskStore("approve-for-me"), "task_1", None, "alice", "codex-native", id="no-source"
        ),
        pytest.param(
            _TaskStore(None), "task_1", _RUN_SESSION, "alice", "codex-native", id="no-mode"
        ),
        pytest.param(
            _TaskStore("approve-for-me"),
            "task_1",
            _RUN_SESSION,
            "bob",
            "codex-native",
            id="other-owner",
        ),
        pytest.param(
            _TaskStore("approve-for-me"),
            "task_1",
            _RUN_SESSION,
            "alice",
            "claude-native",
            id="unsupported",
        ),
        pytest.param(
            _TaskStore("approve-for-me"), "task_1", _RUN_SESSION, "alice", None, id="no-harness"
        ),
    ],
)
async def test_session_keeps_its_agent_default_without_an_applicable_mode(
    store: _TaskStore | None,
    task_id: str | None,
    source: str | None,
    user_id: str,
    harness: str | None,
) -> None:
    options = await automation_session_launch_options(
        store, task_id, source_session_id=source, user_id=user_id, harness=harness
    )
    assert options is None


_CODEX_APPROVAL_MODE = "omnigent.codex_native.approval_mode"
_CLAUDE_PERMISSION_MODE = "omnigent.claude_native.permission_mode"
_CODEX_ARGS = PERMISSION_LAUNCH_ARGS["codex-native"]
_CODEX_FULL_ACCESS = (_CODEX_ARGS["full-access"], {})


@pytest.mark.parametrize(
    ("harness", "labels", "launch_args", "on_creator_host", "expected"),
    [
        pytest.param("codex-native", {}, _CODEX_ARGS["full-access"], True, _CODEX_FULL_ACCESS),
        # Codex resumes with the same settings however the args spell them.
        pytest.param(
            "codex-native",
            {},
            ["-s", "danger-full-access", "-a", "never", "-c", 'approvals_reviewer="user"'],
            True,
            _CODEX_FULL_ACCESS,
            id="codex-spelling",
        ),
        pytest.param(
            "codex-native",
            {},
            ["--dangerously-bypass-approvals-and-sandbox"],
            True,
            _CODEX_FULL_ACCESS,
            id="codex-bypass-flag",
        ),
        # No preset matches, so none is widened to fit.
        pytest.param(
            "codex-native",
            {},
            ["--ask-for-approval", "never", "--sandbox", "workspace-write"],
            True,
            None,
            id="codex-no-preset",
        ),
        pytest.param(
            "codex-native",
            {},
            ["-c", 'default_permissions=":danger-full-access"'],
            True,
            _CODEX_FULL_ACCESS,
            id="codex-full-access-profile",
        ),
        pytest.param(
            "codex-native",
            {},
            ["-c", 'default_permissions="team"', "-c", 'approval_policy="never"'],
            True,
            None,
            id="codex-custom-profile",
        ),
        pytest.param(
            "codex-native",
            {},
            [*_CODEX_ARGS["approve-for-me"], "-c", "sandbox_workspace_write.network_access=true"],
            True,
            None,
            id="codex-custom-config",
        ),
        # Text after ``--`` is a prompt, never an option.
        pytest.param(
            "codex-native",
            {},
            ["--", "--dangerously-bypass-approvals-and-sandbox"],
            True,
            None,
            id="codex-prompt-text",
        ),
        pytest.param(
            "codex-native", {}, ["--", "--approve-for-me"], True, None, id="codex-prompt-text-mode"
        ),
        # A file profile can set more than a preset, so none stands in for it...
        pytest.param(
            "codex-native",
            {},
            ["--profile", "restricted", *_CODEX_ARGS["full-access"]],
            True,
            None,
            id="codex-file-profile",
        ),
        # ...though a reported mode that keeps approval still applies.
        pytest.param(
            "codex-native",
            {_CODEX_APPROVAL_MODE: "approve-for-me"},
            ["-p", "restricted", *_CODEX_ARGS["approve-for-me"]],
            True,
            (_CODEX_ARGS["approve-for-me"], {}),
            id="codex-file-profile-reported-mode",
        ),
        pytest.param(
            "claude-native",
            {},
            ["--", "--permission-mode", "bypassPermissions"],
            True,
            None,
            id="claude-prompt-text",
        ),
        # Only Claude Code's and Codex's launch settings are read.
        pytest.param("cursor-native", {}, ["--yolo"], True, None, id="other-harness"),
        pytest.param("pi", {}, None, True, None, id="no-permission-modes"),
        pytest.param(
            "claude-native",
            {},
            ["--permission-mode", "plan", "--permission-mode=acceptEdits"],
            False,
            (["--permission-mode", "acceptEdits"], {}),
            id="claude-last-flag",
        ),
        pytest.param(
            "claude-native",
            {},
            ["--dangerously-skip-permissions"],
            True,
            (["--permission-mode", "bypassPermissions"], {}),
            id="claude-skip-flag",
        ),
        # A switch through the web picker updates only the reported mode.
        pytest.param(
            "codex-native",
            {_CODEX_APPROVAL_MODE: "approve-for-me"},
            _CODEX_ARGS["full-access"],
            True,
            (_CODEX_ARGS["approve-for-me"], {}),
            id="reported-mode",
        ),
        pytest.param(
            "codex-native",
            {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1", _CODEX_APPROVAL_MODE: "full-access"},
            None,
            True,
            (None, {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"}),
            id="bypass",
        ),
        # A bypass launch switched to a mode that asks keeps asking.
        pytest.param(
            "codex-native",
            {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1", _CODEX_APPROVAL_MODE: "ask-for-approval"},
            None,
            True,
            (_CODEX_ARGS["ask-for-approval"], {}),
            id="bypass-switched",
        ),
        # Editors can write the reported mode, so it never skips approval.
        pytest.param(
            "codex-native",
            {_CODEX_APPROVAL_MODE: "full-access"},
            _CODEX_ARGS["approve-for-me"],
            True,
            (_CODEX_ARGS["approve-for-me"], {}),
            id="reported-approval-skipping-mode",
        ),
        pytest.param(
            "claude-native",
            {_CLAUDE_PERMISSION_MODE: "bypassPermissions"},
            None,
            True,
            None,
            id="reported-claude-bypass",
        ),
        pytest.param(
            "claude-native",
            {_CLAUDE_PERMISSION_MODE: "auto"},
            None,
            False,
            (["--permission-mode", "auto"], {}),
            id="claude-off-host",
        ),
        # A mode that skips approval was chosen for the creator's host only.
        pytest.param(
            "codex-native",
            {_CODEX_APPROVAL_MODE: "full-access"},
            _CODEX_ARGS["full-access"],
            False,
            None,
            id="approval-skipping-off-host",
        ),
        pytest.param(
            "claude-native",
            {},
            ["--permission-mode", "bypassPermissions"],
            False,
            None,
            id="claude-bypass-off-host",
        ),
        pytest.param(
            "codex-native",
            {CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"},
            None,
            False,
            None,
            id="bypass-off-host",
        ),
        pytest.param("codex-native", {}, None, True, None, id="mode-unknown"),
        pytest.param(
            "codex-native",
            {_CODEX_APPROVAL_MODE: "unknown"},
            _CODEX_ARGS["approve-for-me"],
            True,
            None,
            id="reported-unknown-over-auto-args",
        ),
        pytest.param(
            "genie",
            {},
            ["--genie-permission-mode", "approve-for-me"],
            True,
            (["--genie-permission-mode", "approve-for-me"], {}),
            id="genie-approve-for-me",
        ),
        pytest.param(
            "genie",
            {},
            ["--genie-permission-mode", "ask-for-approval"],
            True,
            (["--genie-permission-mode", "ask-for-approval"], {}),
            id="genie-ask",
        ),
        # Genie's Full Access is never passed on, even on the creator's host; the create asks.
        pytest.param(
            "genie",
            {},
            ["--genie-permission-mode", "full-access"],
            True,
            None,
            id="genie-full-access-on-host",
        ),
        pytest.param("genie", {}, None, True, None, id="genie-unflagged"),
    ],
)
def test_session_another_session_starts_uses_the_creators_mode(
    harness: str,
    labels: dict[str, str],
    launch_args: list[str] | None,
    on_creator_host: bool,
    expected: tuple[list[str] | None, dict[str, str]] | None,
) -> None:
    creator = SimpleNamespace(labels=labels, terminal_launch_args=launch_args)
    options = creator_session_launch_options(
        creator,
        harness=harness,
        creator_harness=harness,
        on_creator_host=on_creator_host,
    )
    assert options == expected


@pytest.mark.parametrize(
    ("harness", "creator_harness"),
    [("claude-native", "codex-native"), ("codex-native", None), (None, "codex-native")],
)
def test_creator_mode_needs_the_same_harness(
    harness: str | None, creator_harness: str | None
) -> None:
    """Each harness has its own vocabulary, so a mode never carries across harnesses."""
    creator = SimpleNamespace(
        labels={_CODEX_APPROVAL_MODE: "approve-for-me"},
        terminal_launch_args=_CODEX_ARGS["approve-for-me"],
    )
    options = creator_session_launch_options(
        creator, harness=harness, creator_harness=creator_harness, on_creator_host=True
    )
    assert options is None


@pytest.mark.parametrize(
    ("harness", "launch_args", "expected"),
    [
        ("cursor-native", ["--yolo"], "yolo"),
        ("devin-native", ["--permission-mode", "smart"], "smart"),
        # Text after ``--`` is the prompt, not an option.
        ("cursor-native", ["--", "--yolo"], None),
    ],
)
def test_other_harnesses_report_their_launch_mode_without_passing_it_on(
    harness: str, launch_args: list[str], expected: str | None
) -> None:
    """Only Claude Code's and Codex's launch settings pass a mode to a session they start."""
    session = SimpleNamespace(labels={}, terminal_launch_args=launch_args)
    assert session_permission_mode(session, harness) == expected
    options = creator_session_launch_options(
        session, harness=harness, creator_harness=harness, on_creator_host=True
    )
    assert options is None


@pytest.mark.parametrize(
    ("launch_args", "expected"),
    [
        pytest.param(PERMISSION_LAUNCH_ARGS["pi-native"]["ask"], "ask", id="ask-mode"),
        pytest.param(["--model", "m", "--omnigent-approval=ask"], "ask", id="ask-mode-with-args"),
        pytest.param(None, "check", id="no-mode"),
    ],
)
def test_pi_keeps_the_scheduled_task_review_only_in_its_ask_mode(
    launch_args: list[str] | None, expected: str
) -> None:
    """Pi asks a person only in Omnigent's ``ask`` mode, so only there does it keep the review."""
    session = SimpleNamespace(
        parent_conversation_id=None, labels={}, terminal_launch_args=launch_args
    )
    assert scheduled_task_review(session, "pi-native") == expected


_CUSTOM_HANDLER_CONFIG = yaml.dump(
    {
        "spec_version": 1,
        "name": "custom-handler-agent",
        "executor": {"type": "omnigent", "config": {"harness": "claude-sdk"}},
        "guardrails": {
            "policies": {
                "custom_gate": {
                    "type": "function",
                    "on": ["tool_call"],
                    "function": {"path": "example_org.policies.custom_gate", "arguments": {}},
                }
            }
        },
    }
)


def _store_custom_handler_bundle(store: LocalArtifactStore, location: str) -> None:
    store.put(location, bundle_files({"config.yaml": _CUSTOM_HANDLER_CONFIG.encode()}))


@pytest.fixture()
def real_agent_cache(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> AgentCache:
    # Single-user mode is the test-suite default; disable it so the registry check applies.
    monkeypatch.setattr(agent_cache_module, "local_single_user_enabled", lambda: False)
    store = LocalArtifactStore(str(tmp_path / "artifacts"))
    _store_custom_handler_bundle(store, "ag_custom/h1")
    return AgentCache(artifact_store=store, cache_dir=tmp_path / "cache")


@pytest.mark.asyncio
async def test_operator_agent_with_custom_handler_loads_for_scheduled_harness(
    real_agent_cache: AgentCache,
) -> None:
    """An operator-authored agent keeps its custom handler on the scheduled harness path."""
    agent = Agent(
        id="ag_custom",
        created_at=0,
        name="custom-handler-agent",
        bundle_location="ag_custom/h1",
        kind="server",
    )
    assert agent.operator_authored

    harness, executor = await _scheduled_agent_executor(agent, real_agent_cache)

    assert harness == "claude-sdk"
    assert executor is not None


@pytest.mark.asyncio
async def test_tenant_agent_with_custom_handler_is_not_loaded_for_scheduled_harness(
    real_agent_cache: AgentCache,
) -> None:
    """A tenant (user) agent with an unregistered handler gets no executor from this path."""
    agent = Agent(
        id="ag_custom",
        created_at=0,
        name="custom-handler-agent",
        bundle_location="ag_custom/h1",
        kind="user",
        created_by="someone@example.com",
    )
    assert not agent.operator_authored

    assert await _scheduled_agent_executor(agent, real_agent_cache) == (None, None)


@pytest.mark.parametrize(
    ("launch_args", "expected"),
    [
        # An unflagged session's mode isn't named, so the review stays, as before Genie had modes.
        (None, "ask"),
        # Approve for me's reviewer never sees Omnigent's tools: the review stays.
        (["--genie-permission-mode", "approve-for-me"], "ask"),
        (["--genie-permission-mode", "ask-for-approval"], "ask"),
        # Full Access is approval-skipping, so the check gives way.
        (["--genie-permission-mode", "full-access"], "check_updates"),
    ],
)
def test_genie_modes_keep_the_scheduled_task_review_unless_they_skip_approval(
    launch_args: list[str], expected: str
) -> None:
    session = SimpleNamespace(
        parent_conversation_id=None,
        labels={},
        terminal_launch_args=launch_args,
    )

    assert scheduled_task_review(session, "genie") == expected


@dataclass(frozen=True)
class _Member:
    """A session in a watcher's chain, saved to the database with its mode and owner."""

    mode: str
    owner: str | None = "ana"
    harness: str = "claude-native"
    launch_args: list[str] | None = None
    labels: dict[str, str] = field(default_factory=dict)
    extra_readers: int = 0


def _persist_chain(db_uri: str, members: list[_Member], *, links: Sequence[str] = ()) -> list[str]:
    """Save *members* as one chain, each started by the one before; return their ids.

    *links* names how each session after the first points at its creator: ``"parent"``
    (the default), ``"label"`` for a top-level session with only the created-by label,
    or ``"both"``.
    """
    store = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    ids: list[str] = []
    for index, member in enumerate(members):
        link = links[index - 1] if 0 < index <= len(links) else "parent"
        session = store.create_conversation(
            parent_conversation_id=ids[-1] if ids and link != "label" else None
        )
        args = member.launch_args
        if args is None:
            args = PERMISSION_LAUNCH_ARGS[member.harness][member.mode]
        store.update_conversation(
            session.id, harness_override=member.harness, terminal_launch_args=args
        )
        labels = dict(member.labels)
        if ids and link != "parent":
            labels[CREATED_BY_SESSION_LABEL_KEY] = ids[-1]
        if member.harness == "claude-native":
            labels[_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY] = member.mode
        if labels:
            store.set_labels(session.id, labels)
        if member.owner is not None:
            permissions.ensure_user(member.owner)
            permissions.grant(member.owner, session.id, LEVEL_OWNER)
        for reader_index in range(member.extra_readers):
            reader = f"crowd-{reader_index:03d}@example.test"
            permissions.ensure_user(reader)
            permissions.grant(reader, session.id, LEVEL_READ)
        ids.append(session.id)
    return ids


_CODEX_APPROVE_FOR_ME = _Member(
    "approve-for-me",
    harness="codex-native",
    labels={_CODEX_APPROVAL_MODE: "approve-for-me"},
)
_CURSOR_AUTO_REVIEW_ROOT = _Member(
    "auto-review", harness="cursor-native", launch_args=["--auto-review"]
)


@pytest.mark.parametrize(
    ("members", "worker_harness", "expected"),
    [
        pytest.param([_Member("auto")] * 2, "claude-native", True, id="same-mode-chain"),
        pytest.param(
            [_Member("auto"), _Member("default"), _Member("auto")],
            "claude-native",
            True,
            id="stricter-middle-session",
        ),
        pytest.param(
            [_Member("bypassPermissions"), _Member("default"), _Member("bypassPermissions")],
            "claude-native",
            True,
            id="approval-skipping-root-and-worker",
        ),
        pytest.param(
            [_CODEX_APPROVE_FOR_ME, _CODEX_APPROVE_FOR_ME],
            "codex-native",
            True,
            id="codex-approve-for-me-chain",
        ),
        pytest.param(
            [_Member("bypassPermissions"), _Member("auto")],
            "claude-native",
            False,
            id="automatic-child-under-full-access-root",
        ),
        pytest.param(
            [_Member("auto"), _Member("dontAsk")],
            "claude-native",
            False,
            id="deny-child",
        ),
        pytest.param(
            [
                _Member("auto", labels={CREATED_BY_SESSION_LABEL_KEY: "conv_parent"}),
                _Member("auto"),
            ],
            "claude-native",
            False,
            id="agent-started-root",
        ),
        pytest.param(
            [
                _Member("auto"),
                _Member("auto", labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: "sched_1"}),
            ],
            "claude-native",
            False,
            id="automation-in-chain",
        ),
        pytest.param(
            [_Member("auto"), _Member("auto", owner="ben")],
            "claude-native",
            False,
            id="different-owner",
        ),
        pytest.param(
            [_Member("auto"), _Member("auto", extra_readers=100)],
            "claude-native",
            False,
            id="owner-scan-cut-short",
        ),
        pytest.param(
            [_Member("default"), _Member("default")],
            "claude-native",
            False,
            id="manual-root",
        ),
        pytest.param(
            [_Member("auto"), _Member("bypassPermissions")],
            "claude-native",
            False,
            id="looser-child-under-automatic-root",
        ),
        pytest.param(
            [_Member("dontAsk"), _Member("dontAsk")],
            "claude-native",
            False,
            id="deny-root",
        ),
        pytest.param(
            [_Member("auto"), _Member("auto", owner=None)],
            "claude-native",
            False,
            id="owner-missing",
        ),
        pytest.param(
            [
                _Member("auto"),
                _Member("bypassPermissions", labels={_CLAUDE_PERMISSION_MODE: "auto"}),
            ],
            "claude-native",
            False,
            id="reported-mode-disagrees-with-launch",
        ),
        pytest.param(
            [
                _CURSOR_AUTO_REVIEW_ROOT,
                _Member("plan", harness="cursor-native", launch_args=["--mode", "plan", "--yolo"]),
            ],
            "cursor-native",
            False,
            id="cursor-yolo-beside-a-preset",
        ),
        pytest.param(
            [
                _Member("auto"),
                _Member("approve-for-me", harness="codex-native", launch_args=[]),
            ],
            "codex-native",
            False,
            id="mode-named-by-no-launch-arg",
        ),
        pytest.param(
            [_Member("auto"), _Member("auto")],
            "claude-sdk",
            False,
            id="harness-without-named-modes",
        ),
        pytest.param(
            [_Member("auto")] * MAX_WATCH_APPROVAL_CHAIN_SESSIONS,
            "claude-native",
            True,
            id="chain-at-the-depth-limit",
        ),
        pytest.param(
            [_Member("auto")] * (MAX_WATCH_APPROVAL_CHAIN_SESSIONS + 1),
            "claude-native",
            False,
            id="chain-past-the-depth-limit",
        ),
        pytest.param(
            [_Member("auto"), _Member("approve-for-me", harness="genie")],
            "genie",
            False,
            id="genie-automatic-worker-under-automatic-root",
        ),
    ],
)
def test_watcher_skip_follows_only_a_chain_it_can_vouch_for(
    db_uri: str, members: list[_Member], worker_harness: str, expected: bool
) -> None:
    """A worker's watchers skip the card only in one owner's chain at the root's mode or less."""
    ids = _persist_chain(db_uri, members)
    store = SqlAlchemyConversationStore(db_uri)
    assert watcher_approval_skip_allowed(ids[-1], worker_harness, store) is expected


_CODEX_FULL_ACCESS = _Member("full-access", harness="codex-native")


@pytest.mark.parametrize(
    ("members", "links", "worker_harness", "expected"),
    [
        pytest.param([_CODEX_FULL_ACCESS] * 2, ["label"], "codex-native", True, id="codex-worker"),
        pytest.param([_Member("auto")] * 2, ["label"], "claude-native", True, id="auto-worker"),
        pytest.param(
            [_Member("auto")] * 3,
            ["parent", "label"],
            "claude-native",
            True,
            id="worker-of-a-child",
        ),
        pytest.param([_Member("auto")] * 2, ["both"], "claude-native", True, id="links-agree"),
        pytest.param(
            [_Member("auto"), _Member("auto", owner="ben")],
            ["label"],
            "claude-native",
            False,
            id="different-owner",
        ),
        pytest.param(
            [_Member("auto"), _Member("bypassPermissions")],
            ["label"],
            "claude-native",
            False,
            id="looser-worker",
        ),
        pytest.param(
            [_Member("auto"), _Member("auto")],
            ["label"],
            "claude-sdk",
            False,
            id="harness-without-named-modes",
        ),
    ],
)
def test_watcher_skip_follows_a_created_by_link(
    db_uri: str,
    members: list[_Member],
    links: list[str],
    worker_harness: str,
    expected: bool,
) -> None:
    """A workflow worker is often a top-level session that only its label ties to its creator."""
    ids = _persist_chain(db_uri, members, links=links)
    store = SqlAlchemyConversationStore(db_uri)
    assert watcher_approval_skip_allowed(ids[-1], worker_harness, store) is expected


@pytest.mark.parametrize(
    "broken_label", ["intact", "disagrees-with-parent", "missing-session", "cycle"]
)
def test_watcher_skip_asks_when_a_created_by_label_cannot_be_traced(
    db_uri: str, broken_label: str
) -> None:
    """A label that names another session than the parent, no saved session, or a loop asks."""
    other, root_id, worker_id = _persist_chain(
        db_uri, [_Member("auto"), _Member("auto"), _Member("auto")], links=["label", "parent"]
    )
    store = SqlAlchemyConversationStore(db_uri)
    if broken_label == "disagrees-with-parent":
        store.set_labels(worker_id, {CREATED_BY_SESSION_LABEL_KEY: other})
    elif broken_label == "missing-session":
        store.set_labels(root_id, {CREATED_BY_SESSION_LABEL_KEY: "0" * 32})
    elif broken_label == "cycle":
        store.set_labels(other, {CREATED_BY_SESSION_LABEL_KEY: worker_id})
    expected = broken_label == "intact"
    assert watcher_approval_skip_allowed(worker_id, "claude-native", store) is expected


_CURSOR_YOLO = _Member("yolo", harness="cursor-native")
_CURSOR_YOLO_WITH_EXTRA_ARGS = _Member(
    "yolo",
    harness="cursor-native",
    launch_args=[*PERMISSION_LAUNCH_ARGS["cursor-native"]["yolo"], "--verbose"],
)


@pytest.fixture
def worker_task_chain_review_on() -> Iterator[None]:
    """Serve ``worker_task_chain_review`` as on for the test."""
    with serving_features({Feature.WORKER_TASK_CHAIN_REVIEW}):
        yield


@pytest.mark.usefixtures("worker_task_chain_review_on")
@pytest.mark.parametrize(
    ("members", "links", "worker_harness", "expected"),
    [
        pytest.param(
            [_CODEX_FULL_ACCESS] * 2, ["label"], "codex-native", "check_updates", id="codex-worker"
        ),
        pytest.param(
            [_Member("auto")] * 3,
            ["parent", "label"],
            "claude-native",
            "check_updates",
            id="worker-of-a-child",
        ),
        pytest.param(
            [_CURSOR_YOLO, _CURSOR_YOLO_WITH_EXTRA_ARGS],
            ["label"],
            "cursor-native",
            "check",
            id="stricter-worker",
        ),
        pytest.param(
            [_CURSOR_YOLO_WITH_EXTRA_ARGS, _CURSOR_YOLO],
            ["label"],
            "cursor-native",
            "check",
            id="stricter-root",
        ),
        # Its watch skips the card, but a session a person started in that mode asks.
        pytest.param(
            [_Member("auto"), _Member("default")],
            ["label"],
            "claude-native",
            "ask",
            id="manual-worker",
        ),
        pytest.param(
            [_Member("bypassPermissions"), _Member("default"), _Member("bypassPermissions")],
            ["parent", "label"],
            "claude-native",
            "ask",
            id="manual-middle-session",
        ),
        pytest.param(
            [_Member("auto"), _Member("auto", owner="ben")],
            ["label"],
            "claude-native",
            "ask",
            id="different-owner",
        ),
        pytest.param(
            [_Member("auto"), _Member("auto")],
            ["label"],
            "claude-sdk",
            "ask",
            id="claude-sdk-worker",
        ),
        pytest.param(
            [
                _Member("auto"),
                _Member("auto", labels={SCHEDULED_TASK_ORIGIN_LABEL_KEY: "sched_1"}),
            ],
            ["label"],
            "claude-native",
            "ask",
            id="scheduled-worker",
        ),
    ],
)
def test_worker_task_review_is_the_strictest_in_its_chain(
    db_uri: str,
    members: list[_Member],
    links: list[str],
    worker_harness: str,
    expected: str,
) -> None:
    """A worker's task changes get the review of the strictest session in a qualifying chain."""
    ids = _persist_chain(db_uri, members, links=links)
    store = SqlAlchemyConversationStore(db_uri)
    assert worker_scheduled_task_review(ids[-1], worker_harness, store) == expected


def test_worker_task_review_asks_without_reading_while_its_flag_is_off(db_uri: str) -> None:
    """Off, a worker that would qualify still asks, and its chain isn't read."""
    ids = _persist_chain(db_uri, [_Member("auto"), _Member("auto")], links=["label"])
    store = SqlAlchemyConversationStore(db_uri)
    statements: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        statements.append(statement)

    engine = get_or_create_engine(db_uri)
    sa.event.listen(engine, "before_cursor_execute", record)
    try:
        with serving_features(set()):
            assert worker_scheduled_task_review(ids[-1], "claude-native", store) == "ask"
    finally:
        sa.event.remove(engine, "before_cursor_execute", record)
    assert statements == []
    with serving_features({Feature.WORKER_TASK_CHAIN_REVIEW}):
        assert worker_scheduled_task_review(ids[-1], "claude-native", store) == "check_updates"


@pytest.mark.usefixtures("worker_task_chain_review_on")
def test_worker_task_review_asks_when_its_chain_cannot_be_traced(
    db_uri: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A label naming another session than the parent, or a read error, keeps the card."""
    other, root_id, worker_id = _persist_chain(
        db_uri, [_Member("auto"), _Member("auto"), _Member("auto")], links=["label", "parent"]
    )
    store = SqlAlchemyConversationStore(db_uri)
    store.set_labels(worker_id, {CREATED_BY_SESSION_LABEL_KEY: other})
    assert worker_scheduled_task_review(worker_id, "claude-native", store) == "ask"
    store.set_labels(worker_id, {CREATED_BY_SESSION_LABEL_KEY: root_id})
    assert worker_scheduled_task_review(worker_id, "claude-native", store) == "check_updates"
    engine = get_or_create_engine(db_uri)

    def refuse(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if "FROM conversations " in statement:
            raise RuntimeError("database unavailable")

    sa.event.listen(engine, "before_cursor_execute", refuse)
    try:
        assert worker_scheduled_task_review(worker_id, "claude-native", store) == "ask"
    finally:
        sa.event.remove(engine, "before_cursor_execute", refuse)
    assert "Could not check the session chain" in caplog.text


def test_watcher_skip_reads_a_middle_session_at_the_check(db_uri: str) -> None:
    """A middle session moved to edit-automatic after the chain was saved keeps the card."""
    ids = _persist_chain(db_uri, [_Member("auto"), _Member("auto"), _Member("auto")])
    store = SqlAlchemyConversationStore(db_uri)
    store.update_conversation(
        ids[1],
        harness_override="claude-native",
        terminal_launch_args=PERMISSION_LAUNCH_ARGS["claude-native"]["acceptEdits"],
    )
    store.set_labels(ids[1], {_CLAUDE_NATIVE_LAUNCH_PERMISSION_MODE_LABEL_KEY: "acceptEdits"})
    assert watcher_approval_skip_allowed(ids[-1], "claude-native", store) is False


def _set_parent(db_uri: str, conversation_id: str, parent_id: str) -> None:
    """Point *conversation_id* at *parent_id* in the database, bypassing the store."""
    with sa.orm.Session(get_or_create_engine(db_uri)) as session, session.begin():
        session.execute(
            sa.update(SqlConversation)
            .where(SqlConversation.id == conversation_id)
            .values(parent_conversation_id=parent_id)
        )


@pytest.mark.parametrize("broken_link", ["missing-parent", "cycle"])
def test_watcher_skip_asks_for_a_chain_with_a_broken_link(db_uri: str, broken_link: str) -> None:
    """A parent the store does not hold, or a cycle, keeps the card.

    The public API cannot write either, so the links are rewritten in the database.
    """
    root_id, worker_id = _persist_chain(db_uri, [_Member("auto"), _Member("auto")])
    if broken_link == "missing-parent":
        _set_parent(db_uri, worker_id, "0" * 32)  # a well-formed id no row holds
    else:
        _set_parent(db_uri, root_id, worker_id)
    store = SqlAlchemyConversationStore(db_uri)
    assert watcher_approval_skip_allowed(worker_id, "claude-native", store) is False


@pytest.mark.parametrize(
    "failing_table",
    ["conversations", "session_permissions"],
    ids=["session-rows", "owner-grants"],
)
def test_watcher_skip_asks_when_a_chain_read_fails(
    db_uri: str, failing_table: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A database error while reading the chain keeps the card and says why."""
    ids = _persist_chain(db_uri, [_Member("auto"), _Member("auto")])
    store = SqlAlchemyConversationStore(db_uri)
    engine = get_or_create_engine(db_uri)

    def refuse(_conn: Any, _cursor: Any, statement: str, *_args: Any) -> None:
        if f"FROM {failing_table} " in statement:
            raise RuntimeError("database unavailable")

    sa.event.listen(engine, "before_cursor_execute", refuse)
    try:
        assert watcher_approval_skip_allowed(ids[-1], "claude-native", store) is False
    finally:
        sa.event.remove(engine, "before_cursor_execute", refuse)
    assert "Could not check the session chain" in caplog.text

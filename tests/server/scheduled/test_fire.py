"""Scheduled fires preserve authorization, failure history and live reconnect admission.

Exercises the ``on_fire`` callback the scheduler invokes when a task is due:

* **Re-read invariant** — the armed timer is never trusted; the row is re-read
  and a missing / non-active row is a logged no-op.
* **Create + grant + record** — an active task creates a conversation, writes
  the ``LEVEL_OWNER`` grant (resolving a NULL owner to ``"local"``), launches
  the runner via the injected launch seam, and records the run.
* **Fire-and-forget** — ``on_fire`` returns before the launch seam completes so
  the scheduler timer can re-arm immediately; a launch failure is swallowed and
  never propagates out of ``on_fire``.

The runner-launch integration is injected as a seam so the orchestration is
unit-tested without a live host/runner.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import threading
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy.exc import IntegrityError
from starlette.datastructures import Headers

from omnigent.db.account_authority import account_checks_scope
from omnigent.db.db_models import current_workspace_id
from omnigent.db.utils import generate_agent_id
from omnigent.entities import (
    ScheduledTask,
    ScheduledTaskPermission,
    ScheduledTaskRun,
    SessionPermission,
    StoredFile,
)
from omnigent.entities.scheduled_task import ScheduledTaskPolicy
from omnigent.server.auth import LEVEL_OWNER, LEVEL_READ, RESERVED_USER_LOCAL, RESERVED_USER_PUBLIC
from omnigent.server.bundles import bundle_location
from omnigent.server.feature_flags import Feature, FeatureFlags, resolve_feature_flags
from omnigent.server.routes._host_worktree import (
    WORKTREE_ROOT_LABEL_KEY,
    worktree_root_fingerprint,
)
from omnigent.server.scheduled import fire as fire_mod
from omnigent.server.scheduled.dispatch_scheduler import TRIGGER_POLL_SECONDS
from omnigent.server.scheduled.fire import (
    BUSY_QUIET_SECONDS,
    BUSY_SKIP_MAX_SECONDS,
    CONTEXT_FULL_ERROR_CODE,
    FireDeps,
    build_busy_until,
    build_on_fire,
    build_run_now,
    build_session_awaits_answer,
    build_session_busy,
)
from omnigent.server.scheduled.schedule import continued_sandbox_host_id
from omnigent.server.scheduled.source_session import (
    run_copy_dropped_label_keys,
    run_prompt_text,
)
from omnigent.server.scheduled.task_policies import task_policy_id
from omnigent.server.schemas import SessionEventInput
from omnigent.server.session_journal import open_store as open_journal_store
from omnigent.server.workflows import open_store as open_workflow_store
from omnigent.server.scheduled.name_template import NameTemplateError
from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
from omnigent.stores.artifact_store.local import LocalArtifactStore
from omnigent.stores.conversation_store import (
    CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY,
    FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
    FORK_SOURCE_LABEL_KEY,
    MUTED_LABEL_KEY,
    RUNNER_LIVENESS_TTL_S,
    SCHEDULED_TASK_ORIGIN_LABEL_KEY,
    SCHEDULED_TASK_POLICIES_CLEARED,
    SCHEDULED_TASK_POLICIES_LABEL_KEY,
    SCHEDULED_TASK_RUN_LABEL_KEY,
    SCHEDULED_TASK_SOURCE_LABEL_KEY,
    ConversationStore,
    SessionActivity,
    muted_label_key,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.host_store import host_is_live
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
from omnigent.stores.policy_store import SessionPolicyNameConflict
from tests._helpers.statements import recorded_statements
from tests.server.helpers import build_agent_bundle

# The trigger form's saved state; see encodeTriggerPrompt in web/.../triggerTemplates.ts.
TRIGGER_HEADER = '<!-- omnigent-trigger v1 {"source":"jira","instructions":"--\\u003e"} -->\n'

# ── Fakes ──────────────────────────────────────────────────────────────────


@dataclass
class _FakeConversation:
    id: str
    agent_id: str
    workspace: str | None = None
    host_id: str | None = None
    git_branch: str | None = None
    labels: dict[str, str] = field(default_factory=dict)
    runner_id: str | None = None
    archived: bool = False
    session_usage: dict[str, Any] = field(default_factory=dict)
    live_status: str | None = None
    runner_last_seen: int | None = None
    parent_conversation_id: str | None = None
    root_conversation_id: str = ""
    terminal_launch_args: list[str] | None = None
    harness_override: str | None = None
    title: str | None = None
    project_id: str | None = None

    def __post_init__(self) -> None:
        self.root_conversation_id = self.root_conversation_id or self.id


@dataclass
class _FakeAgent:
    id: str
    bundle_location: str | None = None
    session_id: str | None = None
    name: str = "assistant"
    created_by: str | None = None

    @property
    def operator_authored(self) -> bool:
        return self.session_id is None and self.created_by is None


class FakeAgentStore:
    supports_user_agents = False

    def __init__(self, agents: dict[str, _FakeAgent] | None = None) -> None:
        self.agents = agents or {"ag_1": _FakeAgent("ag_1")}

    def get(self, agent_id: str) -> _FakeAgent | None:
        return self.agents.get(agent_id)


class _FakeExecutor:
    def __init__(
        self,
        harness: str,
        reasoning_effort: str | None = None,
        permission_mode: str | None = None,
    ) -> None:
        # Mirrors AgentSpec.executor: a canonical harness in ``config['harness']``
        # (falls back to ``type``). The permission-mode injection reads this to
        # confirm a claude-native agent before adding ``--permission-mode``.
        self.type = harness
        self.config: dict[str, Any] = {"harness": harness}
        if permission_mode is not None:
            self.config["permission_mode"] = permission_mode
        self.reasoning_effort = reasoning_effort


class _FakeSpec:
    def __init__(
        self,
        harness: str,
        reasoning_effort: str | None = None,
        permission_mode: str | None = None,
    ) -> None:
        self.executor = _FakeExecutor(harness, reasoning_effort, permission_mode)


class _FakeLoadedAgent:
    def __init__(
        self,
        harness: str,
        reasoning_effort: str | None = None,
        permission_mode: str | None = None,
    ) -> None:
        self.spec = _FakeSpec(harness, reasoning_effort, permission_mode)


class FakeAgentCache:
    """Resolves an agent id to a spec with a fixed harness (for launch gating)."""

    def __init__(
        self,
        harness: str = "claude-native",
        reasoning_effort: str | None = None,
        permission_mode: str | None = None,
        *,
        executor_type: str | None = None,
    ) -> None:
        self._harness = harness
        self._reasoning_effort = reasoning_effort
        self._permission_mode = permission_mode
        self._executor_type = executor_type

    def load(self, agent_id: str, bundle_location: str, **_: Any) -> _FakeLoadedAgent:
        loaded = _FakeLoadedAgent(self._harness, self._reasoning_effort, self._permission_mode)
        if self._executor_type is not None:
            loaded.spec.executor.type = self._executor_type
        return loaded

    def load_spec(self, agent_id: str, bundle_location: str, **_: Any) -> Any:
        from omnigent.spec import AgentSpec, ExecutorSpec

        executor = _FakeExecutor(self._harness, self._reasoning_effort, self._permission_mode)
        return AgentSpec(
            spec_version=1,
            name="assistant",
            executor=ExecutorSpec(type=executor.type, config=executor.config),
        )


class FakeScheduledTaskStore:
    """Records update/create_run calls and serves get() from a dict."""

    def __init__(self, rows: dict[str, ScheduledTask] | None = None) -> None:
        self._rows = rows or {}
        self.updates: list[dict[str, Any]] = []
        self.clear_calls: list[tuple[str, str, bool]] = []
        self.runs: list[dict[str, Any]] = []
        self.get_workspace_ids: list[int] = []
        self.update_workspace_ids: list[int] = []
        self.run_workspace_ids: list[int] = []
        self.running_runs: dict[str, ScheduledTaskRun] = {}
        self.run_updates: list[dict[str, Any]] = []
        self.adopted: list[tuple[str, str]] = []
        self.adopt_outcome = "adopted"
        self.adopted_hosts: list[str | None] = []
        # Fail adopt_session, after committing the session when ``adopt_commits``.
        self.adopt_error: Exception | None = None
        self.adopt_commits = False
        self.released: list[tuple[str, str]] = []

    def get(self, scheduled_task_id: str) -> ScheduledTask | None:
        self.get_workspace_ids.append(current_workspace_id())
        return self._rows.get(scheduled_task_id) or next(
            (t for t in self._rows.values() if t.id == scheduled_task_id), None
        )

    def update(self, scheduled_task_id: str, **kwargs: Any) -> ScheduledTask | None:
        self.update_workspace_ids.append(current_workspace_id())
        self.updates.append({"id": scheduled_task_id, **kwargs})
        return self._rows.get(scheduled_task_id)

    def clear_project_id(self, scheduled_task_id: str, project_id: str) -> bool:
        row = self._rows.get(scheduled_task_id)
        cleared = row is not None and row.project_id == project_id
        self.clear_calls.append((scheduled_task_id, project_id, cleared))
        if cleared:
            self.updates.append({"id": scheduled_task_id, "project_id": None})
        return cleared

    def create_run(
        self,
        run_id: str,
        scheduled_task_id: str,
        status: str,
        scheduled_at: int,
        **kwargs: Any,
    ) -> Any:
        self.run_workspace_ids.append(current_workspace_id())
        self.runs.append(
            {
                "run_id": run_id,
                "scheduled_task_id": scheduled_task_id,
                "status": status,
                "scheduled_at": scheduled_at,
                **kwargs,
            }
        )
        return None

    def adopt_session(
        self,
        scheduled_task_id: str,
        session_id: str,
        *,
        snapshot: ScheduledTask,
        host_id: str | None = None,
    ) -> str:
        self.adopted.append((scheduled_task_id, session_id))
        self.adopted_hosts.append(host_id)
        if self.adopt_error is not None:
            if self.adopt_commits:
                key = next(k for k, t in self._rows.items() if t.id == scheduled_task_id)
                self._rows[key] = replace(self._rows[key], session_id=session_id)
            raise self.adopt_error
        return self.adopt_outcome

    def release_session(self, scheduled_task_id: str, session_id: str) -> bool:
        key = next((k for k, t in self._rows.items() if t.id == scheduled_task_id), None)
        if key is None or self._rows[key].session_id != session_id:
            return False
        self._rows[key] = replace(self._rows[key], session_id=None)
        self.released.append((scheduled_task_id, session_id))
        return True

    def get_running_run_by_conversation(self, conversation_id: str) -> Any:
        if conversation_id in self.running_runs:
            seeded = self.running_runs[conversation_id]
            return seeded if seeded.status == "running" else None
        for run in self.runs:
            if run["conversation_id"] == conversation_id and run["status"] == "running":
                return SimpleNamespace(id=run["run_id"])
        return None

    def has_starting_run_for_conversation(self, conversation_id: str) -> bool:
        return any(
            run.get("conversation_id") == conversation_id and run["status"] == "starting"
            for run in self.runs
        )

    def update_run(self, run_id: str, **kwargs: Any) -> Any:
        self.run_updates.append({"id": run_id, **kwargs})
        for conversation_id, seeded in self.running_runs.items():
            if seeded.id == run_id:
                self.running_runs[conversation_id] = replace(
                    seeded, status=kwargs.get("status", seeded.status)
                )
                return None
        run = next(run for run in self.runs if run["run_id"] == run_id)
        run.update(**kwargs)
        return None


class FakeStartupInputs:
    """Records saved prompts and launch failures in call order."""

    def __init__(self, calls: list[str] | None = None) -> None:
        self.calls = calls if calls is not None else []
        self.enqueued: list[dict[str, Any]] = []
        self.launch_failures: list[tuple[str, str]] = []

    async def enqueue(
        self,
        session_id: str,
        event: SessionEventInput,
        *,
        user_id: str | None,
        headers: Headers,
        first: bool = True,
        factory_level_cap: int | None = None,
        user_authored: bool = False,
    ) -> None:
        self.calls.append("enqueue")
        self.enqueued.append(
            {"session_id": session_id, "event": event, "user_id": user_id, "headers": headers}
        )

    async def record_launch_failure(self, session_id: str, reason: Any) -> str:
        reason = await reason() if callable(reason) else reason
        self.launch_failures.append((session_id, reason))
        return reason


class SequencedScheduledTaskStore(FakeScheduledTaskStore):
    """Returns scripted rows for consecutive get() calls."""

    def __init__(self, sequence: list[ScheduledTask | None]) -> None:
        super().__init__()
        self._sequence = sequence

    def get(self, scheduled_task_id: str) -> ScheduledTask | None:
        self.get_workspace_ids.append(current_workspace_id())
        if self._sequence:
            return self._sequence.pop(0)
        return None


class FakeConversationStore:
    create_background_task = ConversationStore.create_background_task

    def __init__(self, *, fail_create: bool = False) -> None:
        self.created: list[dict[str, Any]] = []
        self.updated: list[dict[str, Any]] = []
        self.create_workspace_ids: list[int] = []
        self._seq = 0
        self.fail_create = fail_create
        self.label_writes: dict[str, dict[str, str]] = {}
        # Every value written to a session's policies label, in order.
        self.policy_marks: list[str] = []
        self.deleted: list[str] = []
        self.forked: list[dict[str, Any]] = []
        self.host_bindings: list[tuple[str, str, str | None, str | None]] = []

    async def delete_conversation(self, conversation_id: str) -> bool:
        self.deleted.append(conversation_id)
        return True

    def create_conversation(self, **kwargs: Any) -> _FakeConversation:
        self.create_workspace_ids.append(current_workspace_id())
        if self.fail_create:
            raise RuntimeError("create failed")
        self._seq += 1
        conv = _FakeConversation(
            id=kwargs.get("conversation_id") or f"conv_{self._seq}",
            agent_id=kwargs.get("agent_id", ""),
            workspace=kwargs.get("workspace"),
            host_id=kwargs.get("host_id"),
            git_branch=kwargs.get("git_branch"),
            labels=dict(kwargs.get("labels", {})),
            harness_override=kwargs.get("harness_override"),
        )
        self.created.append(kwargs)
        return conv

    def update_conversation(self, conversation_id: str, **kwargs: Any) -> _FakeConversation:
        self.updated.append({"id": conversation_id, **kwargs})
        return _FakeConversation(id=conversation_id, agent_id="")

    def set_labels(self, conversation_id: str, labels: dict[str, str]) -> None:
        self.label_writes[conversation_id] = dict(labels)
        if SCHEDULED_TASK_POLICIES_LABEL_KEY in labels:
            self.policy_marks.append(labels[SCHEDULED_TASK_POLICIES_LABEL_KEY])

    def replace_label_if(
        self, conversation_id: str, key: str, *, expected: str | None, value: str | None
    ) -> bool:
        current = getattr(self, "existing", {}).get(conversation_id)
        if current is None or current.labels.get(key) != expected:
            return False
        self.set_labels(conversation_id, {} if value is None else {key: value})
        return True

    def swap_label(self, conversation_id: str, key: str, value: str) -> str | None:
        self.set_labels(conversation_id, {key: value})
        return None

    def update_scheduled_run_label(
        self, conversation_id: str, run_id: str, *, action: str
    ) -> None:
        from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY

        if action == "begin":
            self.swap_label(conversation_id, SCHEDULED_TASK_RUN_LABEL_KEY, run_id)

    def clear_host_binding(
        self, conversation_id: str, *, return_conversation: bool = True, **kwargs: Any
    ) -> _FakeConversation | None:
        self.updated.append({"id": conversation_id, "clear_host_binding": kwargs})
        return _FakeConversation(id=conversation_id, agent_id="") if return_conversation else None

    def fork_conversation(self, source_conversation_id: str, **kwargs: Any) -> _FakeConversation:
        self._seq += 1
        self.forked.append({"source_id": source_conversation_id, **kwargs})
        return _FakeConversation(
            id=f"conv_{self._seq}",
            agent_id=kwargs.get("agent_id") or "",
            labels=dict(kwargs.get("extra_labels") or {}),
        )

    def list_items(self, conversation_id: str, **kwargs: Any) -> SimpleNamespace:
        if conversation_id != "conv_source":
            return SimpleNamespace(data=[], has_more=False, last_id=None)
        # An automation's source copy holds the finished reply it was copied through.
        reply = SimpleNamespace(
            type="message",
            status="completed",
            response_id="resp_source",
            data=SimpleNamespace(role="assistant"),
        )
        return SimpleNamespace(data=[reply], has_more=False, last_id=None)

    def set_host_id(
        self,
        conversation_id: str,
        host_id: str,
        workspace: str | None = None,
        git_branch: str | None = None,
    ) -> _FakeConversation:
        self.host_bindings.append((conversation_id, host_id, workspace, git_branch))
        return _FakeConversation(
            id=conversation_id, agent_id="ag_1", host_id=host_id, workspace=workspace
        )

    def get_conversation(self, conversation_id: str) -> _FakeConversation | None:
        return _FakeConversation(id=conversation_id, agent_id="ag_1")


class FakePermissionStore:
    def __init__(
        self,
        *,
        fail_grant: bool = False,
        fail_grant_users: set[str] | None = None,
        users: set[str] | None = None,
        task_grantees: list[str] | None = None,
    ) -> None:
        self.ensured: list[str] = []
        self.grants: list[tuple[str, str, int]] = []
        # The automation's grantees; ``None`` is a store without automation grants.
        self.task_grantees = task_grantees
        self.deleted_task_grants: list[str] = []
        self.grant_workspace_ids: list[int] = []
        self.fail_grant = fail_grant
        # Fail only grants to these user ids (e.g. just the public grant),
        # leaving the owner grant to succeed.
        self.fail_grant_users = fail_grant_users or set()
        # ``None`` means every owner exists (the default for most tests).
        self.users: set[str] | None = set(users) if users is not None else None
        # Sessions no user has owner access to; every other session is owned.
        self.unowned: set[str] = set()

    def ensure_user(self, user_id: str, *, is_admin: bool = False) -> None:
        self.ensured.append(user_id)
        if self.users is not None:
            self.users.add(user_id)

    def user_exists(self, user_id: str) -> bool:
        return self.users is None or user_id in self.users

    def get_user(self, user_id: str):
        from omnigent.entities.account import Account

        return Account(user_id, False, None, None, False) if self.user_exists(user_id) else None

    def check_access(self, user_id: str | None, conversation_id: str, required_level: int) -> bool:
        return conversation_id not in self.unowned

    def is_admin(self, user_id: str) -> bool:
        return False

    def grant(self, user_id: str, conversation_id: str, level: int) -> Any:
        self.grant_workspace_ids.append(current_workspace_id())
        if self.fail_grant or user_id in self.fail_grant_users:
            raise RuntimeError("grant failed")
        self.grants.append((user_id, conversation_id, level))
        return None

    def grant_if_absent(self, user_id: str, conversation_id: str, level: int) -> bool:
        if self.get(user_id, conversation_id) is not None:
            return False
        self.grant(user_id, conversation_id, level)
        return True

    def get(self, user_id: str, conversation_id: str) -> SessionPermission | None:
        held = [g for g in self.grants if g[:2] == (user_id, conversation_id)]
        return SessionPermission(*held[-1]) if held else None

    @property
    def supports_scheduled_task_grants(self) -> bool:
        return self.task_grantees is not None

    def list_for_scheduled_task(self, scheduled_task_id: str, **_: Any) -> tuple[list[Any], None]:
        grantees = self.task_grantees or []
        return [ScheduledTaskPermission(u, scheduled_task_id, LEVEL_READ) for u in grantees], None

    def resolve_scheduled_task_access(self, principals: list[str], task_id: str) -> int | None:
        return LEVEL_READ if set(principals) & set(self.task_grantees or []) else None

    def list_for_session(self, conversation_id: str, **_: Any) -> tuple[list[Any], None]:
        return [SessionPermission(*g) for g in self.grants if g[1] == conversation_id], None

    # Its session reads are already direct, as the store defaults assume.
    get_direct = PermissionStore.get_direct
    list_direct_for_session = PermissionStore.list_direct_for_session
    public_grantees = PermissionStore.public_grantees

    def delete_for_scheduled_task(self, scheduled_task_id: str) -> int:
        self.deleted_task_grants.append(scheduled_task_id)
        return 0


@dataclass
class _FakeHost:
    host_id: str
    user_id: str
    account_generation: str | None = None
    # Non-None marks a server-managed sandbox host; the unpinned connected-host
    # resolver skips these so an automation never reuses an existing sandbox.
    sandbox_provider: str | None = None
    # A dormant managed host still has its provider, even without a sandbox id.
    sandbox_id: str | None = None
    # A live host is online and recently seen (``host_is_live``).
    status: str = "offline"
    updated_at: int = 0


class _FakeSandboxConfig:
    """Minimal stand-in for ManagedSandboxDeployment in fire tests."""

    def __init__(
        self,
        *,
        managed_launch_supported: bool = True,
        mcp_selection: Any | None = None,
        others: Mapping[str, Any] | None = None,
    ) -> None:
        self.managed_launch_supported = managed_launch_supported
        # The provider a fresh managed run launches on, and how it records MCP services.
        self.default = SimpleNamespace(provider="box", mcp_selection=mcp_selection)
        self.configs = (
            self.default,
            *(
                SimpleNamespace(provider=name, mcp_selection=selection)
                for name, selection in (others or {}).items()
            ),
        )

    def recorded(self, provider: str | None) -> Any:
        return next((c for c in self.configs if c.provider == provider), self.default)


class FakeHostStore:
    def __init__(self, hosts: dict[str, _FakeHost] | None = None) -> None:
        self.hosts = hosts or {}
        # Host-row reads, so a test can bound what a path costs the hosts table.
        self.reads = 0

    def get_host(self, host_id: str) -> _FakeHost | None:
        self.reads += 1
        return self.hosts.get(host_id)

    def owner_may_have_online_host(
        self, owner_id: str, *, user_hosts_only: bool = False, ttl_s: int | None = None
    ) -> bool:
        self.reads += 1
        return any(
            (host.user_id or RESERVED_USER_LOCAL) == owner_id
            and not (user_hosts_only and host.sandbox_provider is not None)
            and host_is_live(host, ttl_s=ttl_s)
            for host in self.hosts.values()
            if host is not None
        )

    def list_hosts(self, owner: str) -> list[_FakeHost]:
        # Mirrors the real store: most-recently-active first. Insertion order in
        # the dict stands in for that ordering here.
        return [h for h in self.hosts.values() if h.user_id == owner]


class FakeHostConn:
    def __init__(self, registered_with_managed_token: bool = False, host=None) -> None:
        self.registered_with_managed_token = registered_with_managed_token
        self.owner = host.user_id if host is not None else None
        self.account_generation = host.account_generation if host is not None else None
        self.last_frame_at = 0


class FakeHostRegistry:
    def __init__(
        self, online: set[str] | None = None, sandbox_hosts: set[str] | None = None
    ) -> None:
        self.online = online or set()
        self.hosts = {}
        self.frame_times = {}
        # Hosts whose live connection authenticated with a managed launch token.
        self.sandbox_hosts = sandbox_hosts or set()

    def get(self, host_id: str) -> object | None:
        host = self.hosts.get(host_id)
        if host_id in self.sandbox_hosts or host_id in self.online:
            conn = FakeHostConn(
                registered_with_managed_token=host_id in self.sandbox_hosts,
                host=host,
            )
            conn.last_frame_at = self.frame_times.get(host_id, 0)
            return conn
        return None

    def online_host_ids(self):
        return sorted(self.online | self.sandbox_hosts)


class FakePolicyStore:
    """Records policy create/delete calls and serves them back per session."""

    def __init__(self, *, fail_create: bool = False) -> None:
        self.created: list[dict[str, Any]] = []
        self.deleted: list[str] = []
        self.fail_create = fail_create
        self.session_reads = 0
        # How many of the next syncs fail, and what each later one changed.
        self.sync_failures = 0
        self.sync_changes: list[int] = []

    def _live(self, session_id: str) -> list[Any]:
        return [
            SimpleNamespace(
                id=p["policy_id"],
                name=p["name"],
                handler=p["handler"],
                factory_params=p["factory_params"],
                enabled=p["enabled"],
            )
            for p in self.created
            if p["session_id"] == session_id and p["policy_id"] not in self.deleted
        ]

    def list_for_session(self, session_id: str) -> list[Any]:
        self.session_reads += 1
        return self._live(session_id)

    def get(self, policy_id: str, session_id: str) -> Any:
        return next((p for p in self._live(session_id) if p.id == policy_id), None)

    def update(
        self,
        policy_id: str,
        session_id: str,
        *,
        factory_params: dict[str, Any] | None = None,
        enabled: bool | None = None,
    ) -> Any:
        row = next(
            (
                p
                for p in self.created
                if (p["policy_id"], p["session_id"]) == (policy_id, session_id)
                and policy_id not in self.deleted
            ),
            None,
        )
        if row is None:
            return None
        if factory_params is not None:
            row["factory_params"] = factory_params
        if enabled is not None:
            row["enabled"] = enabled
        return SimpleNamespace(id=policy_id, name=row["name"])

    def delete(self, policy_id: str, session_id: str) -> bool:
        self.deleted.append(policy_id)
        return True

    def sync_managed(self, session_id: str, policies: list[Any], *, manages: Any) -> int:
        """All or nothing, like the real store: a failure leaves every row as it was."""
        self.sync_failures -= 1
        if self.fail_create or self.sync_failures >= 0:
            raise RuntimeError("policy sync failed")
        live = {row.id: row for row in self._live(session_id)}
        wanted = {policy.policy_id: policy for policy in policies}
        for policy_id, policy in wanted.items():
            if any(row.name == policy.name and row.id != policy_id for row in live.values()):
                raise SessionPolicyNameConflict(policy.name)
        changed = 0
        for row in live.values():
            if row.id not in wanted and manages(row.id, row.name):
                self.created = [p for p in self.created if p["policy_id"] != row.id]
                changed += 1
        for policy_id, policy in wanted.items():
            if policy_id not in live:
                self.created.append(
                    {
                        "policy_id": policy_id,
                        "session_id": session_id,
                        "name": policy.name,
                        "type": "python",
                        "handler": policy.handler,
                        "factory_params": policy.factory_params,
                        "enabled": True,
                    }
                )
                changed += 1
        self.sync_changes.append(changed)
        return changed

    def create(
        self,
        policy_id: str,
        session_id: str,
        name: str,
        type: str,
        handler: str,
        factory_params: dict[str, Any] | None = None,
        enabled: bool = True,
    ) -> Any:
        if self.fail_create:
            raise RuntimeError("policy create failed")
        # Like the real store, a name is unique within a session.
        if any(p.name == name for p in self._live(session_id)):
            raise IntegrityError("Duplicate session policy name", params={}, orig=Exception(name))
        self.created.append(
            {
                "policy_id": policy_id,
                "session_id": session_id,
                "name": name,
                "type": type,
                "handler": handler,
                "factory_params": factory_params,
                "enabled": enabled,
            }
        )
        return None


def _deps(sched_store: FakeScheduledTaskStore, **overrides: Any) -> FireDeps:
    host_store = overrides.get("host_store", FakeHostStore())
    host_registry = overrides.get("host_registry", FakeHostRegistry())
    if isinstance(host_registry, FakeHostRegistry) and isinstance(host_store, FakeHostStore):
        host_registry.hosts = host_store.hosts
    return FireDeps(
        scheduled_task_store=sched_store,
        agent_store=overrides.get("agent_store", FakeAgentStore()),
        conversation_store=overrides.get("conversation_store", FakeConversationStore()),
        permission_store=overrides.get("permission_store", FakePermissionStore()),
        policy_store=overrides.get("policy_store"),
        host_store=host_store,
        host_registry=host_registry,
        agent_cache=overrides.get("agent_cache"),
        runner_router=overrides.get("runner_router"),
        tunnel_registry=overrides.get("tunnel_registry"),
        file_store=overrides.get("file_store"),
        artifact_store=overrides.get("artifact_store"),
        sandbox_config=overrides.get("sandbox_config"),
        managed_launches=overrides.get("managed_launches"),
        startup_inputs=overrides.get("startup_inputs"),
        project_store=overrides.get("project_store"),
        single_user_owner=overrides.get("single_user_owner", RESERVED_USER_LOCAL),
        app_state=overrides.get("app_state"),
    )


def _task(**overrides: Any) -> ScheduledTask:
    base: dict[str, Any] = {
        "id": "task_1",
        "name": "nightly",
        "prompt": "do the thing",
        "rrule": "FREQ=HOURLY",
        "user_id": None,
        "agent_id": "ag_1",
        "timezone": "UTC",
        "created_at": 1_800_000_000,
        "workspace_id": 0,
        "state": "active",
        "execution_target": "connected_host",
        "workspace": "/repo",
        "host_id": "host_1",
    }
    base.update(overrides)
    return ScheduledTask(**base)


# ── Tests ────────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("target", ["connected_host", "managed_sandbox"])
@pytest.mark.parametrize("run_now", [False, True])
@pytest.mark.parametrize(
    "epoch,expected", [(1790946300, "2026-10-02 09:05"), (1790998200, "2026-10-02 23:30")]
)
async def test_session_name_uses_worker_start_in_task_timezone(
    monkeypatch: pytest.MonkeyPatch, target: str, run_now: bool, epoch: int, expected: str
) -> None:
    monkeypatch.setattr(fire_mod.time, "time", lambda: epoch)
    task = _task(
        name="Open PR Rebase - {{YYYY-MM-DD HH:mm}}",
        prompt="Do not render {{YYYY}} in the prompt",
        timezone="America/New_York",
        execution_target=target,
        state="paused" if run_now else "active",
    )
    store = FakeScheduledTaskStore(rows={task.id: task})
    conversations = FakeConversationStore()
    launched: list[ScheduledTask] = []

    async def launch(conv: Any, effective: ScheduledTask) -> None:
        launched.append(effective)

    deps = _deps(
        store,
        conversation_store=conversations,
        sandbox_config=_FakeSandboxConfig(),
    )
    callback = (build_run_now if run_now else build_on_fire)(deps, launch_dispatch=launch)
    await callback(0, task.id)
    await _drain()
    assert conversations.created[0]["title"] == "Open PR Rebase - " + expected
    assert store.runs[0]["scheduled_at"] == epoch
    assert store.runs[0]["status"] == "running"
    assert launched[0].prompt == task.prompt


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["invalid", "timezone", "unexpected", "oversize"])
async def test_session_name_failure_is_literal_and_logs_once(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, failure: str
) -> None:
    monkeypatch.setattr(fire_mod.time, "time", lambda: 1790946300)
    task = _task(name="Deploy {{env}} {{YYYY}}", timezone="America/New_York")
    if failure == "timezone":
        task = _task(name="Deploy {{YYYY}}", timezone="unknown/timezone")
    elif failure == "unexpected":

        def broken_render(*args: Any) -> str:
            raise RuntimeError("renderer failed")

        monkeypatch.setattr(fire_mod, "render_session_name", broken_render)
    elif failure == "oversize":

        def oversized_render(*args: Any) -> str:
            raise NameTemplateError("rendered names must be at most 768 Unicode code points")

        monkeypatch.setattr(fire_mod, "render_session_name", oversized_render)
    store = FakeScheduledTaskStore(rows={task.id: task})
    conversations = FakeConversationStore()
    launch = AsyncMock()
    callback = build_on_fire(
        _deps(store, conversation_store=conversations), launch_dispatch=launch
    )
    with caplog.at_level(logging.WARNING, logger=fire_mod.__name__):
        await callback(0, task.id)
        await _drain()
    assert conversations.created[0]["title"] == task.name
    assert store.runs[0]["status"] == "running"
    launch.assert_awaited_once()
    assert len(caplog.records) == 1
    record = caplog.records[0]
    assert record.levelno == (logging.ERROR if failure == "unexpected" else logging.WARNING)
    assert record.name == fire_mod.__name__
    assert task.id in record.message and "name" in record.message
    assert (record.exc_info is not None) == (failure == "unexpected")


@pytest.mark.asyncio
async def test_session_name_plain_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fire_mod.time, "time", lambda: 1790946300)
    conversations = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(name="nightly triage")})
    callback = build_on_fire(
        _deps(store, conversation_store=conversations), launch_dispatch=AsyncMock()
    )
    await callback(0, "task_1")
    await _drain()
    assert conversations.created[0]["title"] == "nightly triage"
    store._rows["task_1"] = _task(name="nightly triage {{YYYY}}")
    await callback(0, "task_1")
    await _drain()
    assert conversations.created[1]["title"] == "nightly triage 2026"


@pytest.mark.asyncio
async def test_session_name_plain_long_identity_without_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(fire_mod.time, "time", lambda: 1790946300)
    name = "x" * 769
    conversations = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(name=name)})
    launch = AsyncMock()
    callback = build_on_fire(
        _deps(store, conversation_store=conversations), launch_dispatch=launch
    )
    with caplog.at_level(logging.WARNING, logger=fire_mod.__name__):
        await callback(0, "task_1")
        await _drain()
    assert conversations.created[0]["title"] == name
    assert store.runs[0]["status"] == "running"
    launch.assert_awaited_once()
    assert caplog.records == []


async def _drain() -> None:
    """Await every in-flight background fire task to completion.

    The fire body uses ``asyncio.to_thread`` (real thread-pool round-trips), so
    a few event-loop ticks aren't enough — await the actual tasks instead.
    """
    for _ in range(50):
        pending = [t for t in fire_mod._PENDING_FIRES if not t.done()]
        if not pending:
            await asyncio.sleep(0)
            if not any(not t.done() for t in fire_mod._PENDING_FIRES):
                return
        await asyncio.gather(*pending, return_exceptions=True)


@pytest.mark.asyncio
async def test_missing_row_is_noop() -> None:
    store = FakeScheduledTaskStore(rows={})  # task_1 absent
    launches: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launches.append(conv)

    on_fire = build_on_fire(_deps(store), launch_dispatch=_launch)
    await on_fire(0, "task_1")
    await _drain()

    assert launches == []
    assert store.runs == []


@pytest.mark.asyncio
async def test_inactive_row_is_noop() -> None:
    store = FakeScheduledTaskStore(rows={"task_1": _task(state="paused")})
    launches: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launches.append(conv)

    on_fire = build_on_fire(_deps(store), launch_dispatch=_launch)
    await on_fire(0, "task_1")
    await _drain()

    assert launches == []
    assert store.runs == []


@pytest.mark.asyncio
async def test_pause_between_on_fire_and_run_fire_is_noop() -> None:
    store = SequencedScheduledTaskStore([_task(), _task(state="paused")])
    conv_store = FakeConversationStore()
    launches: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launches.append(conv)

    on_fire = build_on_fire(_deps(store, conversation_store=conv_store), launch_dispatch=_launch)
    await on_fire(0, "task_1")
    await _drain()

    assert launches == []
    assert conv_store.created == []
    assert store.runs == []


@pytest.mark.asyncio
async def test_delete_between_on_fire_and_run_fire_is_noop() -> None:
    store = SequencedScheduledTaskStore([_task(), None])
    conv_store = FakeConversationStore()
    launches: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launches.append(conv)

    on_fire = build_on_fire(_deps(store, conversation_store=conv_store), launch_dispatch=_launch)
    await on_fire(0, "task_1")
    await _drain()

    assert launches == []
    assert conv_store.created == []
    assert store.runs == []


@pytest.mark.asyncio
@pytest.mark.parametrize("session_mode", ["new", "continue"])
@pytest.mark.parametrize("trigger", [False, True])
@pytest.mark.parametrize("header", ["", TRIGGER_HEADER])
async def test_active_creates_session_grant_and_run(
    session_mode: str, trigger: bool, header: str
) -> None:
    perm = FakePermissionStore()
    conv_store = FakeConversationStore()
    task = _task(
        prompt=header
        + (
            "This automation watches Jira and starts one Omnigent session"
            if trigger
            else "Do the work."
        ),
        session_mode=session_mode,
    )
    store = FakeScheduledTaskStore(rows={"task_1": task})
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append((conv, task))

    on_fire = build_on_fire(
        _deps(
            store,
            permission_store=perm,
            conversation_store=conv_store,
        ),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    # A conversation was created bound to the task's agent.
    assert len(conv_store.created) == 1
    assert conv_store.created[0]["agent_id"] == "ag_1"
    # A task without MCP services adds no selection labels.
    assert not [
        k for k in conv_store.created[0]["labels"] if k.startswith("omnigent.mcp_service.")
    ]
    title = conv_store.created[0]["title"]
    if session_mode == "continue":
        assert title == ("[automation job] nightly" if trigger else "nightly")
    else:
        assert re.fullmatch(r"nightly \(\d{4}-\d{2}-\d{2} \d{2}:\d{2}\)", title)
    # NULL owner resolved to "local" and granted LEVEL_OWNER.
    assert perm.ensured == [RESERVED_USER_LOCAL]
    assert perm.grants and perm.grants[0][0] == RESERVED_USER_LOCAL
    assert perm.grants[0][2] == LEVEL_OWNER
    # The launch seam was invoked.
    assert len(launched) == 1
    # A run row was recorded and last_run_* stamped on the task.
    assert len(store.runs) == 1
    assert any("last_run_at" in u for u in store.updates)
    assert any("last_run_conversation_id" in u for u in store.updates)


@pytest.mark.parametrize("user_id", [None, "alice@example.com"])
@pytest.mark.parametrize("notifications", [True, False])
def test_notifications_off_mutes_each_new_session_for_its_owner(
    user_id: str | None, notifications: bool
) -> None:
    labels = fire_mod._session_labels(_task(user_id=user_id, notifications=notifications))

    muted = {key: value for key, value in labels.items() if key.startswith(MUTED_LABEL_KEY)}
    assert muted == ({} if notifications else {muted_label_key(user_id): "1"})


class _ListLabelSelection:
    """A deployment that records the whole selection in one JSON label."""

    def validate(self, request, services, *, spec, user_id):
        return tuple(services)

    def session_labels(self, services):
        return {"deployment.mcp_services": json.dumps(list(services))} if services else {}

    def selected_services(self, labels):
        return tuple(json.loads(labels.get("deployment.mcp_services", "[]")))


_REGISTRY_LABELS = {"omnigent.mcp_service.github": "1", "omnigent.mcp_service.linear": "1"}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("execution_target", "provider_selection", "expected"),
    [
        ("connected_host", None, _REGISTRY_LABELS),
        ("managed_sandbox", None, _REGISTRY_LABELS),
        (
            "managed_sandbox",
            _ListLabelSelection(),
            {"deployment.mcp_services": '["github", "linear"]'},
        ),
        # A provider's own selection never applies to a run on a connected host.
        ("connected_host", _ListLabelSelection(), _REGISTRY_LABELS),
    ],
    ids=["host", "sandbox-provider-without-one", "sandbox-provider-selection", "host-ignores-it"],
)
async def test_every_fired_session_starts_with_the_task_mcp_services(
    execution_target: str, provider_selection: Any, expected: dict[str, str]
) -> None:
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(
        rows={
            "task_1": _task(mcp_services=("github", "linear"), execution_target=execution_target)
        }
    )

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(
        _deps(
            store,
            conversation_store=conv_store,
            permission_store=FakePermissionStore(),
            sandbox_config=_FakeSandboxConfig(mcp_selection=provider_selection),
        ),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()
    await on_fire(0, "task_1")
    await _drain()

    assert len(conv_store.created) == 2
    for created in conv_store.created:
        assert expected.items() <= created["labels"].items()


class FakeProjectStore:
    def __init__(
        self, existing: set[tuple[str, str | None]], *, config: dict[str, Any] | None = None
    ) -> None:
        self.existing = existing
        self.lookups: list[tuple[str, str | None]] = []
        self.config = config or {}

    def get(self, project_id: str, *, user_id: str | None) -> SimpleNamespace | None:
        self.lookups.append((project_id, user_id))
        found = (project_id, user_id) in self.existing
        return SimpleNamespace(id=project_id, config=self.config) if found else None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task_owner", "single_user_owner", "existing", "filed_into"),
    [
        ("alice@example.com", RESERVED_USER_LOCAL, {("proj_1", "alice@example.com")}, "proj_1"),
        ("alice@example.com", RESERVED_USER_LOCAL, {("proj_1", "bob@example.com")}, None),
        ("alice@example.com", RESERVED_USER_LOCAL, set(), None),
        # A single-user task stores no owner; its projects belong to "local",
        # or to no owner on a server without an auth provider.
        (None, RESERVED_USER_LOCAL, {("proj_1", RESERVED_USER_LOCAL)}, "proj_1"),
        (None, None, {("proj_1", None)}, "proj_1"),
    ],
    ids=["owned", "other-users", "deleted", "single-user-local", "single-user-no-auth"],
)
async def test_fired_session_is_filed_into_the_task_project(
    task_owner: str | None,
    single_user_owner: str | None,
    existing: set[tuple[str, str | None]],
    filed_into: str | None,
) -> None:
    conv_store = FakeConversationStore()
    projects = FakeProjectStore(existing)
    store = FakeScheduledTaskStore(rows={"task_1": _task(user_id=task_owner, project_id="proj_1")})

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(
        _deps(
            store,
            conversation_store=conv_store,
            project_store=projects,
            single_user_owner=single_user_owner,
        ),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    assert conv_store.created[0]["project_id"] == filed_into
    # One lookup per fire, as the task's owner.
    assert projects.lookups == [("proj_1", task_owner or single_user_owner)]
    # A missing project leaves the session unfiled and is cleared from the task;
    # the run still starts.
    assert [run["status"] for run in store.runs] == ["running"]
    cleared = [u for u in store.updates if u.get("project_id", "unset") is None]
    assert len(cleared) == (0 if filed_into else 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task_owner", "single_user_owner", "announced_to"),
    [
        ("alice@example.com", RESERVED_USER_LOCAL, ["alice@example.com"]),
        (None, RESERVED_USER_LOCAL, [RESERVED_USER_LOCAL]),
        (None, None, [None]),
    ],
    ids=["owner", "single-user-local", "single-user-no-auth"],
)
async def test_fired_session_is_pushed_to_the_owners_open_tabs(
    task_owner: str | None,
    single_user_owner: str | None,
    announced_to: list[str | None],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Open sidebars learn of the run, so a project folder shows it without a reload."""
    perm = FakePermissionStore()
    announced: list[tuple[str | None, str, int]] = []
    monkeypatch.setattr(
        fire_mod,
        "_announce_session_added",
        lambda owner, session_id: announced.append((owner, session_id, len(perm.grants))),
    )
    store = FakeScheduledTaskStore(rows={"task_1": _task(user_id=task_owner)})

    async def _launch(conv: Any, task: Any) -> None:
        return None

    deps = _deps(store, permission_store=perm, single_user_owner=single_user_owner)
    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()

    [session_id] = {session for _, session, _ in announced}
    assert [owner for owner, _, _ in announced] == announced_to
    # Announced only once the owner can read it: the stream access-checks it.
    assert all(grants >= 1 for _, _, grants in announced)
    assert session_id == store.runs[0]["conversation_id"]


@pytest.mark.asyncio
async def test_fire_keeps_a_project_the_task_moved_to_mid_fire() -> None:
    stale = _task(project_id="proj_1")
    store = SequencedScheduledTaskStore([stale, stale])
    # The row has moved on to another project by the time the fire clears it.
    store._rows["task_1"] = _task(project_id="proj_2")

    async def _launch(conv: Any, task: Any) -> None:
        return None

    conv_store = FakeConversationStore()
    on_fire = build_on_fire(
        _deps(store, conversation_store=conv_store, project_store=FakeProjectStore(set())),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    # The clear was tried for the stale project and refused, so proj_2 stays.
    assert store.clear_calls == [("task_1", "proj_1", False)]
    assert not [u for u in store.updates if "project_id" in u]
    assert conv_store.created[0]["project_id"] is None


@pytest.mark.asyncio
async def test_fire_runs_unfiled_when_clearing_a_deleted_project_fails() -> None:
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(project_id="proj_1")})

    def _fail_clear(scheduled_task_id: str, project_id: str) -> bool:
        raise RuntimeError("database unavailable")

    store.clear_project_id = _fail_clear

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(
        _deps(store, conversation_store=conv_store, project_store=FakeProjectStore(set())),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    assert conv_store.created[0]["project_id"] is None
    assert [run["status"] for run in store.runs] == ["running"]


@pytest.mark.asyncio
async def test_fire_without_a_project_store_files_nothing() -> None:
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(project_id="proj_1")})

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(_deps(store, conversation_store=conv_store), launch_dispatch=_launch)
    await on_fire(0, "task_1")
    await _drain()

    assert conv_store.created[0]["project_id"] is None


@pytest.mark.asyncio
async def test_a_task_saved_on_another_users_agent_moves_to_its_owners_copy(
    db_uri: str, tmp_path: Path
) -> None:
    """The fire copies another user's agent once and repoints the task, so that
    user's later changes never reach the runs."""
    agents = SqlAlchemyAgentStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_id = generate_agent_id()
    bundle = build_agent_bundle("orion")
    location = bundle_location(agent_id, bundle)
    artifacts.put(location, bundle)
    agents.create_user_agent(agent_id, "orion", location, owner="alice@example.com")
    task = _task(user_id="bob@example.com", agent_id=agent_id)
    store = FakeScheduledTaskStore(rows={"task_1": task})
    deps = _deps(store, agent_store=agents, artifact_store=artifacts)

    moved, bound = await fire_mod._own_task_agent(deps, task)

    copy = agents.get(moved.agent_id)
    assert copy is not None and copy.id != agent_id
    assert (copy.name, copy.created_by) == ("orion", "bob@example.com")
    assert store.updates == [{"id": "task_1", "agent_id": copy.id}]
    assert bound is not None and bound.id == copy.id
    again, _ = await fire_mod._own_task_agent(deps, moved)
    assert again.agent_id == copy.id
    assert len(store.updates) == 1, "the owner's own copy is never copied again"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("checks_enabled", "owner_generation"), [(True, None), (False, "current")]
)
async def test_existing_owner_is_granted_without_ensure_user(
    monkeypatch: pytest.MonkeyPatch, checks_enabled: bool, owner_generation: str | None
) -> None:
    """A real owner's row is never (re)created by the fire path."""
    perm = FakePermissionStore(users={"alice"})
    owner = replace(perm.get_user("alice"), account_generation=owner_generation)
    monkeypatch.setattr(perm, "get_user", lambda _user_id: owner)
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(user_id="alice")})

    async def _launch(conv: Any, task: Any) -> None:
        pass

    on_fire = build_on_fire(
        _deps(store, permission_store=perm, conversation_store=conv_store),
        launch_dispatch=_launch,
    )
    with account_checks_scope(checks_enabled):
        await on_fire(0, "task_1")
        await _drain()

    assert len(conv_store.created) == 1
    assert perm.ensured == []
    assert [(g[0], g[2]) for g in perm.grants] == [("alice", LEVEL_OWNER)]


@pytest.mark.asyncio
@pytest.mark.parametrize("dispatch_enabled", [False, True])
async def test_deleted_owner_disables_task_and_records_failed_run(dispatch_enabled: bool) -> None:
    """A task whose owner no longer exists is disabled, not resurrected."""
    perm = FakePermissionStore(users=set())
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(user_id="alice")})
    scheduler = Mock()
    app_state = SimpleNamespace(
        scheduled_task_scheduler=scheduler,
        scheduled_task_dispatch_enabled=dispatch_enabled,
    )
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv)

    on_fire = build_on_fire(
        _deps(store, permission_store=perm, conversation_store=conv_store, app_state=app_state),
        launch_dispatch=_launch,
    )
    with account_checks_scope(False):
        await on_fire(0, "task_1")
        await _drain()

    assert launched == []
    assert conv_store.created == []
    assert perm.ensured == []
    assert perm.grants == []
    assert {"id": "task_1", "state": "deleted"} in store.updates
    assert perm.deleted_task_grants == ["task_1"]
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "failed"
    assert store.runs[0]["error_code"] == "owner_deleted"
    assert "alice" in store.runs[0]["error"]
    if dispatch_enabled:
        scheduler.remove.assert_not_called()
    else:
        scheduler.remove.assert_called_once_with("task_1")


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("checks_enabled", "task_generation", "owner_generation", "expected_deleted"),
    [
        (False, None, "current", False),
        (True, None, "current", True),
        (False, "current", "current", False),
        (True, "current", "current", False),
        (False, "old", "current", True),
        (True, "old", "current", True),
    ],
)
async def test_owner_generation_check(
    monkeypatch: pytest.MonkeyPatch,
    checks_enabled: bool,
    task_generation: str | None,
    owner_generation: str | None,
    expected_deleted: bool,
) -> None:
    perm = FakePermissionStore(users={"alice"})
    owner = replace(perm.get_user("alice"), account_generation=owner_generation)
    monkeypatch.setattr(perm, "get_user", lambda _user_id: owner)
    task = _task(user_id="alice", account_generation=task_generation)
    deps = _deps(FakeScheduledTaskStore(), permission_store=perm)

    with account_checks_scope(checks_enabled):
        assert await fire_mod._owner_is_deleted(deps, task) is expected_deleted


def _claude_agent_deps(
    store: FakeScheduledTaskStore, conv_store: FakeConversationStore, *, harness: str
) -> FireDeps:
    """Deps whose agent ``ag_1`` resolves to *harness* (for launch-arg gating)."""
    return _deps(
        store,
        permission_store=FakePermissionStore(),
        conversation_store=conv_store,
        agent_store=FakeAgentStore({"ag_1": _FakeAgent("ag_1", bundle_location="ag_1/hash")}),
        agent_cache=FakeAgentCache(harness=harness),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("harness", "mode", "args", "bypass"),
    [
        ("claude-native", "acceptEdits", ["--permission-mode", "acceptEdits"], False),
        (
            "codex-native",
            "full-access",
            ["--sandbox", "danger-full-access", "--ask-for-approval", "never"],
            False,
        ),
        (
            "codex-native",
            "read-only",
            ["--sandbox", "read-only", "--ask-for-approval", "on-request"],
            False,
        ),
        (
            "codex-native",
            "ask-for-approval",
            [
                "--sandbox",
                "workspace-write",
                "--ask-for-approval",
                "on-request",
                "-c",
                'approvals_reviewer="user"',
            ],
            False,
        ),
        (
            "codex-native",
            "approve-for-me",
            [
                "--sandbox",
                "workspace-write",
                "--ask-for-approval",
                "on-request",
                "-c",
                'approvals_reviewer="auto_review"',
            ],
            False,
        ),
        ("codex-native", "default", None, False),
        ("codex-native", "bypass", None, True),
        ("cursor-native", "auto-review", ["--auto-review"], False),
        ("cursor-native", "plan", ["--mode", "plan"], False),
        ("cursor-native", "ask", ["--mode", "ask"], False),
        ("cursor-native", "yolo", ["--yolo"], False),
        ("antigravity-native", "skip", ["--dangerously-skip-permissions"], False),
        ("devin-native", "normal", None, False),
        ("devin-native", "accept-edits", ["--permission-mode", "accept-edits"], False),
        ("devin-native", "smart", ["--permission-mode", "smart"], False),
        ("devin-native", "dangerous", ["--permission-mode", "dangerous"], False),
        # No saved mode: the harness default, except that nobody watches an automation's
        # runs, so a Genie one lets Genie's reviewer approve rather than run with full access.
        ("claude-native", None, None, False),
        ("genie", None, ["--genie-permission-mode", "approve-for-me"], False),
    ],
)
async def test_permission_mode_launch_options(
    harness: str, mode: str | None, args: list[str] | None, bypass: bool
) -> None:
    task = _task(permission_mode=mode)
    deps = _claude_agent_deps(FakeScheduledTaskStore(), FakeConversationStore(), harness=harness)

    agent = deps.agent_store.get(task.agent_id)
    selected, executor = await fire_mod._scheduled_agent_executor(agent, deps.agent_cache)
    launch_args, labels = await fire_mod._permission_mode_launch_options(
        deps, task, agent=agent, harness=selected, executor=executor
    )

    assert launch_args == args
    assert labels == ({CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"} if bypass else {})


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("harness", "mode", "args", "bypass", "project_harness"),
    [
        ("claude-native", "acceptEdits", ["--permission-mode", "acceptEdits"], False, None),
        ("codex-native", "default", None, False, None),
        ("codex-native", "bypass", None, True, None),
        pytest.param("claude-sdk", None, None, False, None, id="legacy-sdk-wrapper"),
        pytest.param(
            "claude-native",
            "default",
            ["--permission-mode", "default"],
            False,
            "codex-native",
            id="shared-mode-before-harness-hints",
        ),
        pytest.param(
            "claude-native",
            "acceptEdits",
            ["--permission-mode", "acceptEdits"],
            False,
            "codex-native",
            id="saved-before-harness-hints",
        ),
    ],
)
async def test_permission_mode_becomes_terminal_launch_args(
    db_uri: str,
    tmp_path: Path,
    harness: str,
    mode: str | None,
    args: list[str] | None,
    bypass: bool,
    project_harness: str | None,
) -> None:
    """Each persisted permission choice reaches its native launch representation."""
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.server.routes._sessions.helpers import _native_coding_agent_for_session
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import SqlAlchemyScheduledTaskStore

    agents = SqlAlchemyAgentStore(db_uri)
    artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
    agent_id = generate_agent_id()
    name = "claude-native-ui" if harness.startswith("claude-") else f"{harness}-ui"
    bundle = build_agent_bundle(
        name, executor={"type": "omnigent", "config": {"harness": harness}}, include_llm=False
    )
    location = bundle_location(agent_id, bundle)
    artifacts.put(location, bundle)
    agents.create(agent_id, name, location)
    cache = AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache")
    permissions = SqlAlchemyPermissionStore(db_uri)
    permissions.ensure_user(RESERVED_USER_LOCAL)
    projects = SqlAlchemyProjectStore(db_uri)
    project = projects.create(
        uuid.uuid4().hex,
        "Automation",
        RESERVED_USER_LOCAL,
        config={"harness": project_harness} if project_harness else {},
    )
    store = SqlAlchemyScheduledTaskStore(db_uri)
    # Persist directly as an older server did, before hints affected validation.
    task = store.create(
        uuid.uuid4().hex,
        "Automation",
        "Review changes",
        "FREQ=HOURLY",
        None,
        agent_id,
        "UTC",
        permission_mode=mode,
        project_id=project.id,
        host_id=_SQL_HOST_ID,
        workspace="/repo",
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    launched = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv.id)

    deps = _deps(
        store,
        agent_store=agents,
        agent_cache=cache,
        artifact_store=artifacts,
        conversation_store=conversations,
        permission_store=permissions,
        project_store=projects,
        host_registry=FakeHostRegistry({_SQL_HOST_ID}),
    )
    await build_on_fire(deps, launch_dispatch=_launch)(0, task.id)
    await _drain()

    (run,) = store.list_runs(task.id)[0]
    assert run.status == "running"
    assert len(launched) == 1
    session = conversations.get_conversation(launched[0])
    assert session is not None
    assert session.terminal_launch_args == args
    assert session.harness_override is None

    expected = "claude-native" if harness == "claude-sdk" else harness
    wrapper = "claude-code-native-ui" if expected == "claude-native" else "codex-native-ui"
    assert session.labels["omnigent.wrapper"] == wrapper
    delivery = _native_coding_agent_for_session(session)
    assert delivery is not None and delivery.harness == expected
    assert session.labels.get(CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY) == ("1" if bypass else None)
    assert store.get(task.id).permission_mode == mode


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("kind", "mode", "expected"),
    [
        ("off", None, None),
        ("task", None, "auto"),
        ("task", "default", "default"),
        ("manager", None, "auto"),
        ("role-copy", None, "auto"),
        ("role-plan", None, "default"),
        ("source-plan", None, None),
    ],
)
async def test_fresh_factory_run_permission_mode(
    kind: str, mode: str | None, expected: str | None
) -> None:
    from omnigent.factory.beta.slack_manager import manager_configuration
    from omnigent.stores.conversation_store import ROLE_APPROVAL_REQUIRED_LABEL_KEY

    project_id = "1" * 32
    task = _task(project_id=project_id, permission_mode=mode)
    conv_store = FakeConversationStore()
    if kind == "manager":
        task = _task(**manager_configuration(project_id, "2" * 32, "C0FORWARD"))
    elif kind in ("role-copy", "role-plan", "source-plan"):
        task = replace(task, source_session_id="conv_source")
        conv_store.get_conversation = lambda conversation_id: _FakeConversation(  # type: ignore[method-assign]
            id=conversation_id,
            agent_id="ag_1",
            labels={ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"} if kind != "source-plan" else {},
            terminal_launch_args=["--permission-mode", "plan"] if kind != "role-copy" else None,
        )
    store = FakeScheduledTaskStore(rows={task.id: task})
    deps = _claude_agent_deps(store, conv_store, harness="claude-native")
    deps.project_store = FakeProjectStore({(project_id, RESERVED_USER_LOCAL)})
    project = SimpleNamespace(
        id=project_id, user_id=RESERVED_USER_LOCAL, config={"factory": {"enabled": True}}
    )
    factory = SimpleNamespace(
        may_be_enabled=lambda: True,
        enabled_for=lambda owner: kind != "off",
        project_active=Mock(return_value=True),
        project=Mock(return_value=project),
        beta_ready=lambda: True,
        beta=SimpleNamespace(get_doc_after_gate=lambda *args: None),
        slack_manager_preflight=lambda *args, **kwargs: None,
        slack_manager_clear_checkpoint=None,
        slack_manager_first_start=None,
    )
    deps.app_state = SimpleNamespace(factory=factory)
    assert len(await _fire_once(deps)) == 1
    assert factory.project_active.call_count == int(mode is None and kind != "off")
    if kind == "manager":
        factory.project.assert_called_once_with(project_id, refresh_gate=False)
        factory.project_active.assert_called_once_with(project)
        assert conv_store.created[0]["project_id"] is None
    else:
        factory.project.assert_not_called()
        assert len(deps.project_store.lookups) == 1
    args = (
        conv_store.forked[0]["override_terminal_launch_args"]
        if task.source_session_id is not None
        else conv_store.created[0]["terminal_launch_args"]
    )
    assert args == (["--permission-mode", expected] if expected else None)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("saved_mode", "error_code", "expected"),
    [
        (
            "bypassPermissions",
            "permission_mode_unsupported",
            ["'bypassPermissions' is not supported by 'codex-native'", "Edit the automation"],
        ),
        (
            "unknown-permission-mode",
            "invalid_input",
            [
                "Unsupported permission_mode: 'unknown-permission-mode'",
                "JSON null (not the string",
            ],
        ),
    ],
)
async def test_incompatible_permission_mode_fails_without_session(
    saved_mode: str, error_code: str, expected: list[str]
) -> None:
    """A saved mode for another harness must not silently fall back to defaults."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(permission_mode=saved_mode)})

    launch = AsyncMock()

    on_fire = build_on_fire(
        _claude_agent_deps(store, conv_store, harness="codex-native"),
        launch_dispatch=launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    launch.assert_not_awaited()
    assert conv_store.created == []
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "failed"
    assert store.runs[0]["error_code"] == error_code
    for fragment in expected:
        assert fragment in store.runs[0]["error"]
    assert store.runs[0]["conversation_id"] is None


def _effort_agent_deps(
    store: FakeScheduledTaskStore,
    conv_store: FakeConversationStore,
    *,
    reasoning_effort: str | None,
) -> FireDeps:
    """Deps whose agent ``ag_1`` resolves to a spec carrying *reasoning_effort*."""
    return _deps(
        store,
        permission_store=FakePermissionStore(),
        conversation_store=conv_store,
        agent_store=FakeAgentStore({"ag_1": _FakeAgent("ag_1", bundle_location="ag_1/hash")}),
        agent_cache=FakeAgentCache(harness="claude-native", reasoning_effort=reasoning_effort),
    )


@pytest.mark.asyncio
async def test_spec_reasoning_effort_seeded_at_fire() -> None:
    """A task with no explicit effort inherits ``executor.reasoning_effort``."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task()})

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(
        _effort_agent_deps(store, conv_store, reasoning_effort="high"),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    assert any(u.get("reasoning_effort") == "high" for u in conv_store.updated)


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_update", [False, True])
async def test_task_reasoning_effort_overrides_spec_at_fire(
    missing_update: bool, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """An explicit task effort wins over the spec default."""
    conv_store = FakeConversationStore()
    if missing_update:
        update = conv_store.update_conversation

        def vanished(*args: Any, **kwargs: Any):
            update(*args, **kwargs)
            return

        monkeypatch.setattr(conv_store, "update_conversation", vanished)
    store = FakeScheduledTaskStore(rows={"task_1": _task(reasoning_effort="low")})

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(
        _effort_agent_deps(store, conv_store, reasoning_effort="high"),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    assert any(u.get("reasoning_effort") == "low" for u in conv_store.updated)
    assert not any(u.get("reasoning_effort") == "high" for u in conv_store.updated)
    if missing_update:
        assert any(
            record.levelno == logging.WARNING
            and "launch settings were not saved" in record.message
            for record in caplog.records
        )


@pytest.mark.asyncio
async def test_no_reasoning_effort_when_spec_has_none() -> None:
    """A task and spec both without effort seed nothing (harness default)."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task()})

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(
        _effort_agent_deps(store, conv_store, reasoning_effort=None),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    assert not any("reasoning_effort" in u for u in conv_store.updated)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("name", "harness", "mode", "wrapper", "project_harness", "executor_type"),
    [
        ("pi-native-ui", "pi-native", None, "pi-native-ui", None, None),
        ("claude-native-ui", "codex-native", "read-only", "codex-native-ui", None, None),
        pytest.param(
            "assistant",
            "claude-native",
            None,
            None,
            "codex-native",
            "omnigent",
            id="ordinary-project",
        ),
        pytest.param(
            "assistant",
            "claude-native",
            None,
            None,
            "codex-native",
            "agents_sdk",
            id="invalid-project-override",
        ),
    ],
)
async def test_native_wrapper_task_stamps_terminal_first_labels(
    name: str,
    harness: str,
    mode: str | None,
    wrapper: str | None,
    project_harness: str | None,
    executor_type: str | None,
) -> None:
    """Native sessions get terminal UI, and only registered wrappers get a wrapper label."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(
        rows={
            "task_1": _task(
                permission_mode=mode,
                project_id="proj_1" if project_harness else None,
            )
        }
    )
    deps = _deps(
        store,
        conversation_store=conv_store,
        agent_store=FakeAgentStore(
            {"ag_1": _FakeAgent("ag_1", bundle_location="ag_1/hash", name=name)}
        ),
        agent_cache=FakeAgentCache(harness=harness, executor_type=executor_type),
        project_store=FakeProjectStore(
            {("proj_1", RESERVED_USER_LOCAL)}, config={"harness": project_harness}
        ),
    )

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(deps, launch_dispatch=_launch)
    await on_fire(0, "task_1")
    await _drain()

    expected_labels = {"omnigent.ui": "terminal"}
    if wrapper is not None:
        expected_labels["omnigent.wrapper"] = wrapper
    assert conv_store.label_writes["conv_1"] == expected_labels
    assert conv_store.created[0].get("harness_override") is None
    if mode is not None:
        assert conv_store.created[0]["terminal_launch_args"] == [
            "--sandbox",
            "read-only",
            "--ask-for-approval",
            "on-request",
        ]


@pytest.mark.asyncio
async def test_non_native_host_bound_task_stamps_repl_terminal_label() -> None:
    """A non-native SDK automation on a host gets ``omnigent.ui = terminal``.

    Its runner auto-creates the omnigent REPL terminal, so the switcher must be
    available from creation — mirroring ``_repl_terminal_ui_labels``.
    """
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task()})
    deps = _deps(
        store,
        conversation_store=conv_store,
        agent_store=FakeAgentStore({"ag_1": _FakeAgent("ag_1", bundle_location="ag_1/hash")}),
        agent_cache=FakeAgentCache(harness="claude-sdk"),
    )

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(deps, launch_dispatch=_launch)
    await on_fire(0, "task_1")
    await _drain()

    assert conv_store.label_writes["conv_1"] == {"omnigent.ui": "terminal"}


@pytest.mark.asyncio
async def test_non_native_task_without_agent_cache_stamps_no_labels() -> None:
    """A non-native SDK task without an agent cache stays Chat-only.

    The REPL-terminal branch needs the cache to resolve the harness, so with no
    cache it can't confirm a terminal — Chat-only, and the fire still succeeds.
    """
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task()})

    async def _launch(conv: Any, task: Any) -> None:
        return None

    # Default _deps leaves agent_cache=None and the default agent is non-native.
    on_fire = build_on_fire(
        _deps(store, conversation_store=conv_store),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    assert len(conv_store.created) == 1
    assert conv_store.label_writes == {}


@pytest.mark.asyncio
async def test_native_wrapper_labels_resolve_without_agent_cache() -> None:
    """Native-wrapper labels come from the agent name, so they need no cache.

    Parity with the interactive create path, which resolves these labels with no
    cache dependency — a deployment with no fire-deps cache must not silently
    drop the switcher for a Pi/OpenCode/etc. automation.
    """
    from omnigent.native.native_coding_agents import PI_NATIVE_AGENT_NAME

    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task()})
    deps = _deps(
        store,
        conversation_store=conv_store,
        agent_store=FakeAgentStore({"ag_1": _FakeAgent("ag_1", name=PI_NATIVE_AGENT_NAME)}),
        # agent_cache left None.
    )

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(deps, launch_dispatch=_launch)
    await on_fire(0, "task_1")
    await _drain()

    assert conv_store.label_writes["conv_1"] == {
        "omnigent.ui": "terminal",
        "omnigent.wrapper": PI_NATIVE_AGENT_NAME,
    }


@pytest.mark.asyncio
async def test_fire_runs_under_task_workspace_scope() -> None:
    perm = FakePermissionStore()
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(workspace_id=42)})

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(
        _deps(store, permission_store=perm, conversation_store=conv_store),
        launch_dispatch=_launch,
    )
    await on_fire(42, "task_1")
    await _drain()

    assert store.get_workspace_ids == [42, 42]
    assert conv_store.create_workspace_ids == [42]
    assert perm.grant_workspace_ids == [42]
    assert store.update_workspace_ids == [42]
    assert store.run_workspace_ids == [42]


@pytest.mark.asyncio
async def test_overlapping_fire_skips_second_launch() -> None:
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task()})
    release = asyncio.Event()

    async def _slow_launch(conv: Any, task: Any) -> None:
        await release.wait()

    on_fire = build_on_fire(
        _deps(store, conversation_store=conv_store),
        launch_dispatch=_slow_launch,
    )
    assert await on_fire(0, "task_1") is True
    assert await on_fire(0, "task_1") is True

    for _ in range(100):
        if conv_store.created:
            break
        await asyncio.sleep(0.01)
    assert len(conv_store.created) == 1
    release.set()
    await _drain()
    assert len(conv_store.created) == 1
    assert len(store.runs) == 1


@pytest.mark.asyncio
async def test_explicit_owner_is_granted() -> None:
    perm = FakePermissionStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(user_id="alice@example.com")})

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(_deps(store, permission_store=perm), launch_dispatch=_launch)
    await on_fire(0, "task_1")
    await _drain()

    assert perm.grants and perm.grants[0][0] == "alice@example.com"


@pytest.mark.asyncio
async def test_connected_host_dispatch_uses_resolved_local_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import omnigent.server.routes._host_launch as host_launch
    import omnigent.server.routes.sessions as sessions_routes

    captured: dict[str, Any] = {}

    def _resolve_host_launch(**kwargs: Any) -> Any:
        captured["user_id"] = kwargs["user_id"]
        return type(
            "Target",
            (),
            {"conv": kwargs["conversation_store"].get_conversation("conv_1"), "conn": object()},
        )()

    async def _launch_runner_on_host(
        conv: Any, conversation_store: Any, host_registry: Any, conn: Any
    ) -> Any:
        return type("Attempt", (), {"error": None, "runner_id": "runner_1"})()

    async def _wait_for_runner_client(*args: Any, **kwargs: Any) -> object:
        return object()

    async def _ensure_runner_session_initialized(*args: Any, **kwargs: Any) -> None:
        return None

    async def _dispatch_session_event_to_runner(*args: Any, **kwargs: Any) -> Any:
        captured["agent_revision"] = kwargs.get("agent_revision")
        return sessions_routes._SessionEventDispatchResult(item_id="item", pending_id=None)

    monkeypatch.setattr(host_launch, "resolve_host_launch", _resolve_host_launch)
    monkeypatch.setattr(sessions_routes, "_launch_runner_on_host", _launch_runner_on_host)
    monkeypatch.setattr(sessions_routes, "_wait_for_runner_client", _wait_for_runner_client)
    monkeypatch.setattr(
        sessions_routes,
        "_ensure_runner_session_initialized",
        _ensure_runner_session_initialized,
    )
    monkeypatch.setattr(
        sessions_routes,
        "_dispatch_session_event_to_runner",
        _dispatch_session_event_to_runner,
    )

    store = FakeScheduledTaskStore(rows={"task_1": _task()})
    dispatch = fire_mod._make_connected_host_dispatch(
        _deps(
            store,
            conversation_store=FakeConversationStore(),
            host_store=FakeHostStore({"host_1": _FakeHost("host_1", RESERVED_USER_LOCAL)}),
            host_registry=FakeHostRegistry(online={"host_1"}),
            agent_store=FakeAgentStore({"ag_1": _FakeAgent("ag_1", bundle_location="ag_1/rev1")}),
        )
    )

    await dispatch(_FakeConversation(id="conv_1", agent_id="ag_1"), _task(user_id=None))

    assert captured["user_id"] == RESERVED_USER_LOCAL
    # The kickoff names the bundle it runs, so the runner sees a later reinstall.
    assert captured["agent_revision"] == "ag_1/rev1"


@pytest.mark.asyncio
@pytest.mark.parametrize("header", ["", TRIGGER_HEADER])
async def test_sent_prompt_tells_the_agent_no_one_is_watching(
    monkeypatch: pytest.MonkeyPatch, header: str
) -> None:
    """The message a fire sends drops the trigger header and ends with the unattended-run note."""
    import omnigent.server.routes.sessions as sessions_routes

    sent: list[SessionEventInput] = []

    async def _ensure_runner_session_initialized(*args: Any, **kwargs: Any) -> None:
        return None

    async def _dispatch_session_event_to_runner(
        session_id: str, conv: Any, event: SessionEventInput, *args: Any, **kwargs: Any
    ) -> sessions_routes._SessionEventDispatchResult:
        sent.append(event)
        return sessions_routes._SessionEventDispatchResult(item_id="item", pending_id=None)

    monkeypatch.setattr(
        sessions_routes, "_ensure_runner_session_initialized", _ensure_runner_session_initialized
    )
    monkeypatch.setattr(
        sessions_routes, "_dispatch_session_event_to_runner", _dispatch_session_event_to_runner
    )
    task = _task(prompt=f"{header}Merge the open Dependabot PRs.\n")
    monkeypatch.setattr(fire_mod.time, "time", lambda: 1_794_895_414.9)

    await fire_mod._send_prompt(
        _deps(FakeScheduledTaskStore(rows={"task_1": task})),
        _FakeConversation(id="conv_1", agent_id="ag_1"),
        object(),
        task,
    )

    assert [event.data["content"] for event in sent] == [
        [
            {
                "type": "input_text",
                "text": "Merge the open Dependabot PRs.\n\n"
                + fire_mod.unattended_run_note(1_794_895_414),
            }
        ]
    ]
    assert task.prompt == f"{header}Merge the open Dependabot PRs.\n"


@pytest.mark.asyncio
async def test_on_fire_returns_before_launch_completes() -> None:
    """on_fire must return fast so the scheduler timer re-arms immediately."""
    store = FakeScheduledTaskStore(rows={"task_1": _task()})
    release = asyncio.Event()
    launch_finished = asyncio.Event()

    async def _slow_launch(conv: Any, task: Any) -> None:
        await release.wait()
        launch_finished.set()

    on_fire = build_on_fire(_deps(store), launch_dispatch=_slow_launch)

    await on_fire(0, "task_1")

    # on_fire returned while the launch is still parked on *release*, which
    # is the property under test: the launch was handed to a background task
    # rather than awaited inline. Asserting on the launch's state instead of
    # a wall-clock budget keeps this honest on a loaded CI runner.
    assert not launch_finished.is_set()
    release.set()
    await _drain()
    assert launch_finished.is_set()


@pytest.mark.asyncio
async def test_launch_failure_is_swallowed() -> None:
    store = FakeScheduledTaskStore(rows={"task_1": _task()})

    async def _boom(conv: Any, task: Any) -> None:
        raise RuntimeError("launch exploded")

    on_fire = build_on_fire(_deps(store), launch_dispatch=_boom)
    # Must not raise, even though the background launch throws.
    await on_fire(0, "task_1")
    await _drain()
    assert store.runs[0]["status"] == "failed"
    assert store.runs[0]["error_code"] == "launch_failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["dispatch", "unexpected"])
async def test_failed_legacy_fire_stops_counting_its_session_as_the_run(
    monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    """A legacy fire notes its session until the run row exists; a failed fire
    must drop that note, whether it records a failed run or never records one."""
    from omnigent.server.scheduled import harness_settings

    store = FakeScheduledTaskStore(rows={"task_1": _task()})
    noted: list[list[str]] = []

    async def _dispatch(conv: Any, task: Any) -> None:
        noted.append(harness_settings._UNRECORDED_LEGACY_RUN_SESSIONS.keys())
        raise RuntimeError("launch exploded")

    if failure == "unexpected":

        def _announce_fails(user_id: Any, session_id: str) -> None:
            noted.append(harness_settings._UNRECORDED_LEGACY_RUN_SESSIONS.keys())
            raise RuntimeError("announce exploded")

        monkeypatch.setattr(fire_mod, "_announce_session_added", _announce_fails)

    on_fire = build_on_fire(_deps(store), launch_dispatch=_dispatch)
    await on_fire(0, "task_1")
    await _drain()
    assert len(noted) == 1 and len(noted[0]) == 1
    assert harness_settings._UNRECORDED_LEGACY_RUN_SESSIONS.keys() == []
    if failure == "dispatch":
        assert store.runs[0]["error_code"] == "launch_failed"
    else:
        # The fire raised before recording a run; the caller's cleanup drops the note.
        assert store.runs == []


@pytest.mark.asyncio
async def test_validation_failure_records_failed_without_session() -> None:
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(model_override="--danger")})

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(
        _deps(store, conversation_store=conv_store),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    assert conv_store.created == []
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "failed"
    assert store.runs[0]["error_code"] == "invalid_input"
    assert store.runs[0]["conversation_id"] is None


@pytest.mark.asyncio
async def test_create_failure_records_failed_without_session() -> None:
    store = FakeScheduledTaskStore(rows={"task_1": _task()})

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(
        _deps(store, conversation_store=FakeConversationStore(fail_create=True)),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "failed"
    assert store.runs[0]["error_code"] == "session_create_failed"
    assert store.runs[0]["conversation_id"] is None


@pytest.mark.asyncio
async def test_grant_failure_records_failed_without_a_deleted_session() -> None:
    store = FakeScheduledTaskStore(rows={"task_1": _task()})
    perm = FakePermissionStore(fail_grant=True)

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(_deps(store, permission_store=perm), launch_dispatch=_launch)
    await on_fire(0, "task_1")
    await _drain()

    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "failed"
    assert store.runs[0]["error_code"] == "owner_grant_failed"
    assert store.runs[0]["conversation_id"] is None


@pytest.mark.asyncio
async def test_unset_host_resolves_owner_online_host_and_runs() -> None:
    """An unset host_id means 'run on the owner's live host', not 'run hostless':
    the fire resolves the owner's online host, creates a session bound to it, and
    records a run."""
    perm = FakePermissionStore()
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(user_id="alice@example.com", host_id=None, workspace="/repo")}
    )
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append((conv, task))

    on_fire = build_on_fire(
        _deps(
            store,
            permission_store=perm,
            conversation_store=conv_store,
            host_store=FakeHostStore({"host_9": _FakeHost("host_9", "alice@example.com")}),
            host_registry=FakeHostRegistry(online={"host_9"}),
        ),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    # The session bound to the RESOLVED host (not None), carrying the workspace.
    assert len(conv_store.created) == 1
    assert conv_store.created[0]["host_id"] == "host_9"
    assert conv_store.created[0]["workspace"] == "/repo"
    # The dispatch saw the resolved host on its effective task.
    assert len(launched) == 1
    assert launched[0][1].host_id == "host_9"
    # A running run was recorded; the stored row keeps its null host_id.
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "running"
    assert store._rows["task_1"].host_id is None


# A repeating task's scheduled run is skipped while its host is offline; a one-time
# task's, or a Run now request's, has no later slot and still fails.
_OFFLINE_HOST_OUTCOMES = pytest.mark.parametrize(
    ("rrule", "run_now", "status"),
    [
        ("FREQ=HOURLY", False, "skipped"),
        ("FREQ=HOURLY;COUNT=1", False, "failed"),
        ("FREQ=HOURLY", True, "failed"),
    ],
    ids=["repeating", "one_time", "run_now"],
)


async def _fire_legacy(deps: FireDeps, *, run_now: bool, launch_dispatch: Any = None) -> None:
    """Fire task_1 once on the legacy path, as its schedule or a Run now request would."""
    if run_now:
        await build_run_now(deps, launch_dispatch=launch_dispatch)(0, "task_1")
    else:
        await build_on_fire(deps, launch_dispatch=launch_dispatch)(0, "task_1")
    await _drain()


@pytest.mark.asyncio
@_OFFLINE_HOST_OUTCOMES
async def test_unset_host_with_no_online_host_records_no_session(
    rrule: str, run_now: bool, status: str, caplog: pytest.LogCaptureFixture
) -> None:
    """An unset host_id with no live host records the no_online_host run, not a no-op,
    and creates no session."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(
        rows={
            "task_1": _task(user_id="alice@example.com", host_id=None, workspace=None, rrule=rrule)
        }
    )
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv)

    deps = _deps(
        store,
        conversation_store=conv_store,
        # Owner has a host, but it is offline (not in the registry).
        host_store=FakeHostStore({"host_9": _FakeHost("host_9", "alice@example.com")}),
        host_registry=FakeHostRegistry(online=set()),
    )
    with caplog.at_level(logging.INFO, logger=fire_mod._logger.name):
        await _fire_legacy(deps, run_now=run_now, launch_dispatch=_launch)

    assert launched == []
    assert conv_store.created == []
    assert [(run["status"], run["error_code"]) for run in store.runs] == [
        (status, "no_online_host")
    ]
    assert store.runs[0]["conversation_id"] is None
    if status == "skipped":
        assert store.runs[0]["error"] == "No host was online, so this run was skipped."
        # One INFO line and no warning: nothing is wrong with the automation.
        assert all(
            record.levelno == logging.INFO
            for record in caplog.records
            if record.name == fire_mod._logger.name
        )


@pytest.mark.asyncio
async def test_no_workspace_resolved_host_launches_with_canonical_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task with no workspace still launches: the fire resolves the host's home
    dir to an ABSOLUTE realpath (never the literal '~') and stores that."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(user_id="alice@example.com", host_id=None, workspace=None)}
    )
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append((conv, task))

    # The default-workspace resolution is a host.stat round-trip; stub it to the
    # canonical home path the host would return so the fire path is exercised
    # without a live host tunnel.
    async def _fake_resolve(deps: Any, host_id: str) -> str:
        assert host_id == "host_9"
        return "/home/alice"

    monkeypatch.setattr(fire_mod, "_resolve_default_workspace", _fake_resolve)

    on_fire = build_on_fire(
        _deps(
            store,
            conversation_store=conv_store,
            host_store=FakeHostStore({"host_9": _FakeHost("host_9", "alice@example.com")}),
            host_registry=FakeHostRegistry(online={"host_9"}),
        ),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    # Resolved host + absolute canonical workspace (not the literal '~').
    assert len(conv_store.created) == 1
    assert conv_store.created[0]["host_id"] == "host_9"
    assert conv_store.created[0]["workspace"] == "/home/alice"
    assert launched[0][1].workspace == "/home/alice"
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "running"


@pytest.mark.asyncio
async def test_pinned_host_no_workspace_defaults_to_host_home(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task that PINS a host but omits the workspace launches on that pinned
    host with the workspace defaulted to its canonical HOME — the pinned host is
    NOT re-resolved to some other live host."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(user_id="alice@example.com", host_id="host_pinned", workspace=None)}
    )
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append((conv, task))

    async def _fake_resolve(deps: Any, host_id: str) -> str:
        # Defaulting runs against the PINNED host, not a re-resolved one.
        assert host_id == "host_pinned"
        return "/home/alice"

    monkeypatch.setattr(fire_mod, "_resolve_default_workspace", _fake_resolve)

    on_fire = build_on_fire(
        _deps(
            store,
            conversation_store=conv_store,
            host_store=FakeHostStore(
                {
                    "host_pinned": _FakeHost("host_pinned", "alice@example.com"),
                    "host_other": _FakeHost("host_other", "alice@example.com"),
                }
            ),
            host_registry=FakeHostRegistry(online={"host_pinned", "host_other"}),
        ),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    assert len(conv_store.created) == 1
    assert conv_store.created[0]["host_id"] == "host_pinned"
    assert conv_store.created[0]["workspace"] == "/home/alice"
    assert launched[0][1].host_id == "host_pinned"
    assert launched[0][1].workspace == "/home/alice"
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "running"


@pytest.mark.asyncio
async def test_pinned_nonowned_host_no_workspace_rejected_before_stat(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Pinning ANOTHER owner's online host with no workspace fails host_not_owned
    WITHOUT dispatching the default-workspace stat RPC to the non-owned host —
    ownership is authorized before any RPC reaches it."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(user_id="alice@example.com", host_id="host_bob", workspace=None)}
    )

    resolve_calls: list[str] = []

    async def _spy_resolve(deps: Any, host_id: str) -> str:
        resolve_calls.append(host_id)
        return "/home/bob"

    monkeypatch.setattr(fire_mod, "_resolve_default_workspace", _spy_resolve)

    on_fire = build_on_fire(
        _deps(
            store,
            conversation_store=conv_store,
            # The pinned host is online but owned by bob, not alice.
            host_store=FakeHostStore({"host_bob": _FakeHost("host_bob", "bob@example.com")}),
            host_registry=FakeHostRegistry(online={"host_bob"}),
        )
    )
    await on_fire(0, "task_1")
    await _drain()

    # Rejected on ownership; NO stat RPC dispatched to the non-owned host.
    assert resolve_calls == []
    assert conv_store.created == []
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "failed"
    assert store.runs[0]["error_code"] == "host_not_owned"
    assert store.runs[0]["conversation_id"] is None


@pytest.mark.asyncio
async def test_no_workspace_unresolvable_home_records_failed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the host can't resolve its home dir, the fire records an honest failed
    run rather than launching with a bogus workspace."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(user_id="alice@example.com", host_id=None, workspace=None)}
    )

    async def _boom(deps: Any, host_id: str) -> str:
        raise fire_mod._CannotLaunchScheduledFire(
            "home dir unresolved", error_code="default_workspace_unresolved"
        )

    monkeypatch.setattr(fire_mod, "_resolve_default_workspace", _boom)

    on_fire = build_on_fire(
        _deps(
            store,
            conversation_store=conv_store,
            host_store=FakeHostStore({"host_9": _FakeHost("host_9", "alice@example.com")}),
            host_registry=FakeHostRegistry(online={"host_9"}),
        )
    )
    await on_fire(0, "task_1")
    await _drain()

    assert conv_store.created == []
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "failed"
    assert store.runs[0]["error_code"] == "default_workspace_unresolved"


@pytest.mark.asyncio
async def test_defaulted_workspace_is_boundary_validated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The resolved default HOME workspace is validated against the agent's
    os_env.cwd boundary, exactly like a caller-supplied one — the check is gated
    on the RESOLVED workspace, not the (null) stored value. A boundary failure
    records a failed run and creates no session."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(user_id="alice@example.com", host_id=None, workspace=None)}
    )

    async def _fake_resolve(deps: Any, host_id: str) -> str:
        return "/home/alice"

    seen: dict[str, Any] = {}

    async def _fake_validate(deps: Any, task: Any, *, validate_workspace: bool):
        # Record that the boundary check was requested for the resolved workspace.
        seen["validate_workspace"] = validate_workspace
        seen["workspace"] = task.workspace
        if validate_workspace:
            return ("workspace is outside the agent boundary", "invalid_input")
        return None

    monkeypatch.setattr(fire_mod, "_resolve_default_workspace", _fake_resolve)
    monkeypatch.setattr(fire_mod, "_validate_fire_session_inputs", _fake_validate)

    # No launch_dispatch override → the real preflight runs, so validation is on.
    on_fire = build_on_fire(
        _deps(
            store,
            conversation_store=conv_store,
            host_store=FakeHostStore({"host_9": _FakeHost("host_9", "alice@example.com")}),
            host_registry=FakeHostRegistry(online={"host_9"}),
        )
    )
    await on_fire(0, "task_1")
    await _drain()

    # The boundary check ran against the resolved absolute workspace.
    assert seen["validate_workspace"] is True
    assert seen["workspace"] == "/home/alice"
    # The boundary failure was recorded honestly; no session was created.
    assert conv_store.created == []
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "failed"
    assert store.runs[0]["error_code"] == "invalid_input"


@pytest.mark.asyncio
async def test_no_host_store_records_failed_when_host_unset() -> None:
    """No host store/registry configured + an unset host is an honest failure."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(host_id=None, workspace=None)})

    on_fire = build_on_fire(
        _deps(store, conversation_store=conv_store, host_store=None, host_registry=None),
    )
    await on_fire(0, "task_1")
    await _drain()

    assert conv_store.created == []
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "failed"
    assert store.runs[0]["error_code"] == "host_registry_unavailable"
    assert store.runs[0]["conversation_id"] is None


@pytest.mark.asyncio
async def test_resolve_default_workspace_returns_canonical_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The default workspace is the host's stat'd canonical home path, not '~'."""
    import omnigent.server.routes._workspace_validation as wsv

    captured: dict[str, Any] = {}

    async def _fake_stat(*, host_registry: Any, host_conn: Any, path: str) -> dict[str, Any]:
        captured["path"] = path
        return {
            "status": "ok",
            "exists": True,
            "type": "directory",
            "canonical_path": "/home/alice",
        }

    monkeypatch.setattr(wsv, "_ask_host_stat", _fake_stat)
    deps = _deps(
        FakeScheduledTaskStore(),
        host_registry=FakeHostRegistry(online={"host_9"}),
    )
    result = await fire_mod._resolve_default_workspace(deps, "host_9")
    assert result == "/home/alice"
    # The server sends the tilde; the host expands it (server never expands ~).
    assert captured["path"] == "~"


@pytest.mark.asyncio
async def test_resolve_default_workspace_raises_when_home_missing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stat that returns no canonical path is an honest launch failure."""
    import omnigent.server.routes._workspace_validation as wsv

    async def _fake_stat(*, host_registry: Any, host_conn: Any, path: str) -> dict[str, Any]:
        return {"status": "ok", "exists": False, "type": None, "canonical_path": None}

    monkeypatch.setattr(wsv, "_ask_host_stat", _fake_stat)
    deps = _deps(
        FakeScheduledTaskStore(),
        host_registry=FakeHostRegistry(online={"host_9"}),
    )
    with pytest.raises(fire_mod._CannotLaunchScheduledFire) as excinfo:
        await fire_mod._resolve_default_workspace(deps, "host_9")
    assert excinfo.value.error_code == "default_workspace_unresolved"


@pytest.mark.asyncio
async def test_no_host_registry_records_failed_without_session() -> None:
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task()})

    on_fire = build_on_fire(
        _deps(store, conversation_store=conv_store, host_store=None, host_registry=None)
    )
    await on_fire(0, "task_1")
    await _drain()

    assert conv_store.created == []
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "failed"
    assert store.runs[0]["error_code"] == "host_registry_unavailable"
    assert store.runs[0]["conversation_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("refusal", "status"),
    [
        ("host_not_found", "failed"),
        ("host_not_owned", "failed"),
        # An existing sandbox is never used, so it counts as no host at all.
        ("existing_sandbox", "skipped"),
    ],
)
async def test_unset_host_is_called_offline_only_when_no_usable_host_is_connected(
    refusal: str, status: str
) -> None:
    """A connected host the owner can't use is a fault to show, not an offline host."""
    owner = "alice@example.com" if refusal == "host_not_owned" else None
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(user_id=owner, host_id=None, workspace=None)}
    )
    registry = FakeHostRegistry(online={"host_x"})
    rows = {
        "host_not_found": {},
        "host_not_owned": {"host_x": _FakeHost("host_x", "bob@example.com")},
        "existing_sandbox": {"host_x": _FakeHost("host_x", None, sandbox_provider="modal")},
    }[refusal]
    deps = _deps(store, host_store=FakeHostStore(rows), host_registry=registry)
    if owner is not None:
        # The connection says it's the owner's host; its row says otherwise.
        registry.hosts = {"host_x": _FakeHost("host_x", owner)}

    await _fire_legacy(deps, run_now=False)

    assert [(run["status"], run["error_code"]) for run in store.runs] == [
        (status, "no_online_host")
    ]


@pytest.mark.asyncio
@_OFFLINE_HOST_OUTCOMES
# Without a workspace, resolving the host's home finds it offline; with one, the preflight.
@pytest.mark.parametrize("workspace", ["/repo", None], ids=["workspace", "home_workspace"])
async def test_offline_connected_host_records_no_session(
    rrule: str, run_now: bool, status: str, workspace: str | None
) -> None:
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(user_id="alice@example.com", rrule=rrule, workspace=workspace)}
    )

    deps = _deps(
        store,
        conversation_store=conv_store,
        host_store=FakeHostStore({"host_1": _FakeHost("host_1", "alice@example.com")}),
        host_registry=FakeHostRegistry(online=set()),
    )
    await _fire_legacy(deps, run_now=run_now)

    assert conv_store.created == []
    assert [(run["status"], run["error_code"]) for run in store.runs] == [(status, "host_offline")]
    assert store.runs[0]["conversation_id"] is None


@pytest.mark.asyncio
async def test_managed_sandbox_without_config_records_failed() -> None:
    """A managed-sandbox task on a server with no sandbox config fails cleanly."""
    store = FakeScheduledTaskStore(rows={"task_1": _task(execution_target="managed_sandbox")})
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv)

    # No sandbox_config on deps → managed launch is unavailable.
    on_fire = build_on_fire(_deps(store), launch_dispatch=_launch)
    await on_fire(0, "task_1")
    await _drain()

    assert launched == []
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "failed"
    assert store.runs[0]["error_code"] == "managed_sandbox_unavailable"


@pytest.mark.asyncio
async def test_managed_sandbox_fires_hostless_via_managed_dispatch() -> None:
    """A managed-sandbox task creates a HOSTLESS session and runs the managed seam."""
    conv_store = FakeConversationStore()
    perm = FakePermissionStore()
    # A managed task carries no host/workspace; even a stale pair is dropped.
    store = FakeScheduledTaskStore(
        rows={
            "task_1": _task(
                execution_target="managed_sandbox", host_id="stale_host", workspace="/stale"
            )
        }
    )
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append((conv, task))

    on_fire = build_on_fire(
        _deps(
            store,
            conversation_store=conv_store,
            permission_store=perm,
            sandbox_config=_FakeSandboxConfig(managed_launch_supported=True),
        ),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    # Session created hostless (the launch binds a fresh sandbox), not on the
    # stale pinned host/workspace.
    assert len(conv_store.created) == 1
    assert conv_store.created[0]["host_id"] is None
    assert conv_store.created[0]["workspace"] is None
    assert len(launched) == 1
    assert perm.grants and perm.grants[0][2] == LEVEL_OWNER
    assert store.runs[0]["status"] == "running"


@pytest.mark.asyncio
async def test_managed_sandbox_permission_resolution_failure_prevents_launch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(execution_target="managed_sandbox", permission_mode="read-only")}
    )
    cache = FakeAgentCache()

    def fail_load(*args: Any, **kwargs: Any) -> Any:
        raise PermissionError("agent cache directory is inaccessible")

    monkeypatch.setattr(cache, "load", fail_load)
    launch = AsyncMock()
    on_fire = build_on_fire(
        _deps(
            store,
            conversation_store=conv_store,
            agent_store=FakeAgentStore({"ag_1": _FakeAgent("ag_1", bundle_location="ag_1/hash")}),
            agent_cache=cache,
            sandbox_config=_FakeSandboxConfig(managed_launch_supported=True),
        ),
        launch_dispatch=launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    launch.assert_not_awaited()
    assert conv_store.created == []
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "failed"
    assert store.runs[0]["error_code"] == "permission_harness_unresolved"
    assert "Cannot resolve the agent's harness" in store.runs[0]["error"]
    assert "Restore access to the agent and retry" in store.runs[0]["error"]
    assert store.runs[0]["conversation_id"] is None


@pytest.mark.asyncio
async def test_managed_sandbox_dispatch_failure_records_one_failed_run() -> None:
    """A managed dispatch failure records exactly one failed run."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(execution_target="managed_sandbox")})

    async def _boom(conv: Any, task: Any) -> None:
        raise RuntimeError("launch failed")

    on_fire = build_on_fire(
        _deps(store, conversation_store=conv_store, sandbox_config=_FakeSandboxConfig()),
        launch_dispatch=_boom,
    )
    await on_fire(0, "task_1")
    await _drain()

    assert len(conv_store.created) == 1
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "failed"
    assert store.runs[0]["error_code"] == "launch_failed"


def _managed_sandbox_config() -> Any:
    from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment

    return ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://server.example.com",
            launcher_factory=lambda: pytest.fail("managed launch is stubbed"),
            token_ttl_s=90000,
            provider="agent_sandbox",
            host_config={"runner": {"idle_timeout_s": 7200}},
        )
    )


async def _drain_managed_launches() -> None:
    """Await the background managed launches fires started."""
    from omnigent.server.routes import sessions

    await asyncio.gather(*list(sessions._managed_launch_tasks), return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("launch_outcome", "workspace", "expected_repositories"),
    [
        ("bound", None, []),
        ("tracker_failed", None, []),
        ("raised", None, []),
        ("bound", "https://github.com/example/runtime", ["https://github.com/example/runtime"]),
        ("bound", "/home/me", []),
    ],
)
async def test_managed_fire_saves_prompt_then_launches_fresh_sandbox(
    monkeypatch: pytest.MonkeyPatch,
    launch_outcome: str,
    workspace: str | None,
    expected_repositories: list[str],
) -> None:
    """A managed fire saves its prompt before provisioning; a failed launch fails the run."""
    from omnigent.server.managed_hosts import ManagedLaunchTracker
    from omnigent.server.routes import sessions

    config = _managed_sandbox_config()
    calls: list[str] = []
    startup = FakeStartupInputs(calls)

    async def launch(**kwargs: Any) -> None:
        calls.append("launch")
        if launch_outcome == "raised":
            raise RuntimeError("allocation failed")
        if launch_outcome == "tracker_failed":
            kwargs["tracker"].fail(kwargs["session_id"], "provider refused")
        else:
            kwargs["tracker"].finish(kwargs["session_id"])

    managed_launch = AsyncMock(side_effect=launch)
    direct_dispatch = AsyncMock()
    monkeypatch.setattr(sessions, "_run_managed_launch", managed_launch)
    monkeypatch.setattr(sessions, "_dispatch_session_event_to_runner", direct_dispatch)
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(execution_target="managed_sandbox", workspace=workspace)}
    )
    conversations = FakeConversationStore()
    on_fire = build_on_fire(
        _deps(
            store,
            sandbox_config=config,
            conversation_store=conversations,
            managed_launches=ManagedLaunchTracker(),
            startup_inputs=startup,
        )
    )

    for _ in range(2):
        await on_fire(0, "task_1")
        await _drain()
        await _drain_managed_launches()

    assert calls == ["enqueue", "launch"] * 2
    assert len({saved["session_id"] for saved in startup.enqueued}) == 2
    # Each fresh fire picks its sandbox host id, records it on its session, and launches under it.
    launched_host_ids = [call.kwargs["host_id"] for call in managed_launch.await_args_list]
    assert all(re.fullmatch(r"[0-9a-f]{32}", host_id) for host_id in launched_host_ids)
    assert len(set(launched_host_ids)) == 2
    from omnigent.server.managed_hosts import REQUESTED_HOST_ID_LABEL_KEY

    labels = [created["labels"] for created in conversations.created]
    assert [label[REQUESTED_HOST_ID_LABEL_KEY] for label in labels] == launched_host_ids
    for saved in startup.enqueued:
        assert saved["user_id"] == RESERVED_USER_LOCAL
        [content] = saved["event"].data["content"]
        assert content["type"] == "input_text"
        run_time = re.search(r"\(Unix time (\d+)\)", content["text"])
        assert run_time is not None
        assert content["text"] == "do the thing\n\n" + fire_mod.unattended_run_note(
            int(run_time.group(1))
        )
        assert saved["headers"].get("x-omnigent-background-session-titles") == "on"
    for call in managed_launch.await_args_list:
        assert call.kwargs["sandbox_config"] is config
        assert call.kwargs["owner"] == RESERVED_USER_LOCAL
        assert call.kwargs.get("relaunch_host") is None
        assert [repo.url for repo in call.kwargs["repos"]] == expected_repositories
    assert len(conversations.created) == 2
    for created in conversations.created:
        assert fire_mod.read_managed_repo_workspaces(created["labels"]) == expected_repositories
    assert config.default.host_config == {"runner": {"idle_timeout_s": 7200}}
    # The saved prompt is delivered by the host's replica, never directly here.
    direct_dispatch.assert_not_awaited()
    if launch_outcome == "bound":
        assert [run["status"] for run in store.runs] == ["running"] * 2
        assert startup.launch_failures == []
    else:
        assert [run["status"] for run in store.runs] == ["failed"] * 2
        assert {run["error_code"] for run in store.runs} == {"launch_failed"}
        assert len(startup.launch_failures) == 2


@pytest.mark.asyncio
async def test_managed_launch_that_cannot_start_fails_run_and_saved_prompt() -> None:
    """A launch that can't be started fails the run and doesn't leave the prompt pending."""
    store = FakeScheduledTaskStore(rows={"task_1": _task(execution_target="managed_sandbox")})
    startup = FakeStartupInputs()
    # No tracker: the launch can't be scheduled after the prompt is saved.
    on_fire = build_on_fire(
        _deps(store, sandbox_config=_managed_sandbox_config(), startup_inputs=startup)
    )

    await on_fire(0, "task_1")
    await _drain()

    assert len(startup.enqueued) == 1
    assert [run["status"] for run in store.runs] == ["failed"]
    assert store.runs[0]["error_code"] == "launch_failed"
    assert [session for session, _ in startup.launch_failures] == [
        startup.enqueued[0]["session_id"]
    ]


@pytest.mark.asyncio
async def test_managed_fire_does_not_block_next_fire_while_provisioning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A fire due while the previous sandbox still provisions runs in its own sandbox."""
    from omnigent.server.managed_hosts import ManagedLaunchTracker
    from omnigent.server.routes import sessions

    release = asyncio.Event()

    async def launch(**kwargs: Any) -> None:
        await release.wait()
        kwargs["tracker"].finish(kwargs["session_id"])

    managed_launch = AsyncMock(side_effect=launch)
    monkeypatch.setattr(sessions, "_run_managed_launch", managed_launch)
    store = FakeScheduledTaskStore(rows={"task_1": _task(execution_target="managed_sandbox")})
    startup = FakeStartupInputs()
    run_now = build_run_now(
        _deps(
            store,
            sandbox_config=_managed_sandbox_config(),
            managed_launches=ManagedLaunchTracker(),
            startup_inputs=startup,
        )
    )

    try:
        for launched in (1, 2):
            assert await run_now(0, "task_1") is True
            await _drain()
            # The launch task reads the host row before it calls the launcher, so poll for it.
            for _ in range(200):
                if managed_launch.await_count == launched:
                    break
                await asyncio.sleep(0.005)
        assert managed_launch.await_count == 2
        assert [run["status"] for run in store.runs] == ["running"] * 2
    finally:
        release.set()
        await _drain_managed_launches()


@pytest.mark.asyncio
@pytest.mark.parametrize("workspace", [None, "/repo"])
@pytest.mark.parametrize("sandbox_id", [None, "sandbox_1"])
async def test_legacy_pinned_sandbox_fails_before_host_rpc(
    monkeypatch: pytest.MonkeyPatch, workspace: str | None, sandbox_id: str | None
) -> None:
    """Stored connected-host tasks cannot reuse a live or dormant managed sandbox."""
    conversations = FakeConversationStore()
    host = _FakeHost(
        "host_1",
        "alice@example.com",
        sandbox_provider="agent_sandbox",
        sandbox_id=sandbox_id,
    )
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(user_id=host.user_id, workspace=workspace)}
    )
    resolve_workspace = AsyncMock()
    monkeypatch.setattr(fire_mod, "_resolve_default_workspace", resolve_workspace)
    on_fire = build_on_fire(
        _deps(
            store,
            conversation_store=conversations,
            host_store=FakeHostStore({host.host_id: host}),
            host_registry=FakeHostRegistry(online={host.host_id}),
        )
    )
    await on_fire(0, "task_1")
    await _drain()

    resolve_workspace.assert_not_awaited()
    assert conversations.created == []
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "failed"
    assert store.runs[0]["error_code"] == "existing_sandbox_not_allowed"


@pytest.mark.asyncio
async def test_resolve_owner_host_skips_sandbox_hosts() -> None:
    """An unpinned connected-host fire never resolves onto an existing sandbox host."""
    # Ordinary authentication does not make a stored sandbox eligible for a fire.
    hosts = {
        "sandbox_1": _FakeHost("sandbox_1", "alice@example.com", sandbox_provider="modal"),
        "host_2": _FakeHost("host_2", "alice@example.com"),
    }
    registry = FakeHostRegistry(online={"sandbox_1", "host_2"})
    registry.frame_times = {"sandbox_1": 2, "host_2": 1}
    deps = _deps(
        FakeScheduledTaskStore(rows={}),
        host_store=FakeHostStore(hosts),
        host_registry=registry,
    )
    assert not registry.get("sandbox_1").registered_with_managed_token
    task = _task(user_id="alice@example.com", host_id=None)
    resolved = await fire_mod._resolve_owner_host(deps, task)
    assert resolved == "host_2"


# ── build_run_now (manual "run now" trigger) ─────────────────────────────────


@pytest.mark.asyncio
async def test_run_now_active_creates_session_grant_and_run() -> None:
    """Run-now fires an active task through the same create/grant/record path."""
    perm = FakePermissionStore()
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task()})
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append((conv, task))

    run_now = build_run_now(
        _deps(store, permission_store=perm, conversation_store=conv_store),
        launch_dispatch=_launch,
    )
    started = await run_now(0, "task_1")
    await _drain()

    assert started is True
    assert len(conv_store.created) == 1
    assert perm.grants and perm.grants[0][2] == LEVEL_OWNER
    assert len(launched) == 1
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "running"


@pytest.mark.asyncio
async def test_run_now_fires_paused_task() -> None:
    """Run-now is a manual override: a PAUSED task still fires (unlike the scheduler)."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(state="paused")})
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv)

    run_now = build_run_now(
        _deps(store, conversation_store=conv_store),
        launch_dispatch=_launch,
    )
    started = await run_now(0, "task_1")
    await _drain()

    assert started is True
    assert len(conv_store.created) == 1
    assert len(launched) == 1
    assert len(store.runs) == 1
    assert store.runs[0]["status"] == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [None, _task(state="deleted")])
async def test_run_now_missing_row_is_noop(row) -> None:
    """Run-now on a deleted/missing task starts nothing and records no run."""
    store = FakeScheduledTaskStore(rows={"task_1": row} if row else {})
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv)

    run_now = build_run_now(_deps(store), launch_dispatch=_launch)
    started = await run_now(0, "task_1")
    await _drain()

    assert started is False
    assert launched == []
    assert store.runs == []


@pytest.mark.asyncio
@pytest.mark.parametrize("retargeted", [False, True])
async def test_run_now_rechecks_deleted_state_before_session_creation(retargeted) -> None:
    original = _task(session_mode="continue", session_id="session-original")
    changed = (
        _task(session_mode="continue", session_id="session-changed")
        if retargeted
        else _task(state="deleted", session_mode="continue", session_id="session-original")
    )
    store = SequencedScheduledTaskStore([original, changed])
    conversations = FakeConversationStore()

    async def launch(conv, task):
        pytest.fail("a deleted task must not launch a runner")

    run_now = build_run_now(_deps(store, conversation_store=conversations), launch_dispatch=launch)
    assert await run_now(0, "task_1", authorized_session_id="session-original") is True
    await _drain()
    assert conversations.created == []
    assert store.runs == []


@pytest.mark.asyncio
async def test_run_now_skips_when_already_in_flight() -> None:
    """A second run-now for the same task is skipped while the first is in flight.

    Shares the ``_IN_FLIGHT_TASKS`` overlap guard with the scheduled path, so a
    manual run cannot double-launch (or collide with a scheduled fire).
    """
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task()})
    release = asyncio.Event()

    async def _slow_launch(conv: Any, task: Any) -> None:
        await release.wait()

    run_now = build_run_now(
        _deps(store, conversation_store=conv_store),
        launch_dispatch=_slow_launch,
    )
    first = await run_now(0, "task_1")
    second = await run_now(0, "task_1")

    for _ in range(100):
        if conv_store.created:
            break
        await asyncio.sleep(0.01)
    assert first is True
    assert second is False
    assert len(conv_store.created) == 1
    release.set()
    await _drain()
    assert len(store.runs) == 1


# ── Cost budget policy attachment ─────────────────────────────────────────


# A server with the automation policies feature on.
_POLICIES_ON = SimpleNamespace(
    feature_flags=FeatureFlags(frozenset({Feature.AUTOMATION_POLICIES}))
)
_TASK_POLICIES = (
    ScheduledTaskPolicy("ask", "omnigent.policies.builtins.safety.ask_on_os_tools"),
    ScheduledTaskPolicy(
        "no_deploy", "omnigent.policies.builtins.safety.block_skills", {"blocked": ["deploy"]}
    ),
)


def _task_policy_ids(session_id: str) -> set[str]:
    return {task_policy_id("task_1", session_id, policy.name) for policy in _TASK_POLICIES}


@pytest.mark.asyncio
async def test_a_new_session_has_the_tasks_policies_before_it_is_launched() -> None:
    policy_store = FakePolicyStore()
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(policies=_TASK_POLICIES)})
    seen_at_launch: list[list[str]] = []

    async def _launch(conv: Any, task: Any) -> None:
        seen_at_launch.append([policy.name for policy in policy_store.list_for_session(conv.id)])

    on_fire = build_on_fire(
        _deps(
            store, conversation_store=conv_store, policy_store=policy_store, app_state=_POLICIES_ON
        ),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    assert seen_at_launch == [["ask", "no_deploy"]]
    assert [(p["type"], p["handler"], p["factory_params"]) for p in policy_store.created] == [
        ("python", policy.handler, policy.factory_params) for policy in _TASK_POLICIES
    ]
    assert conv_store.created[0]["labels"][SCHEDULED_TASK_POLICIES_LABEL_KEY] == "task_1"
    assert store.runs[0]["status"] == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("policy_store", [None, FakePolicyStore(fail_create=True)])
async def test_a_new_session_that_cannot_get_the_tasks_policies_never_runs(
    policy_store: FakePolicyStore | None,
) -> None:
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(policies=_TASK_POLICIES)})

    launched = await _fire_once(
        _deps(
            store, conversation_store=conv_store, policy_store=policy_store, app_state=_POLICIES_ON
        )
    )

    assert launched == []
    assert conv_store.deleted == ["conv_1"]
    [run] = store.runs
    assert (run["status"], run["error_code"]) == ("failed", "session_policies_failed")
    assert run["conversation_id"] is None


@pytest.mark.asyncio
async def test_a_continued_session_gets_the_tasks_policies_on_each_run() -> None:
    conv_store = _ExistingConversationStore(_continued_session())
    policy_store = FakePolicyStore()
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task(policies=_TASK_POLICIES)})
    deps = _deps(
        store, conversation_store=conv_store, policy_store=policy_store, app_state=_POLICIES_ON
    )

    assert len(await _fire_once(deps)) == 1
    assert len(await _fire_once(deps)) == 1

    # The second run found what the first set and wrote nothing.
    assert policy_store.sync_changes == [2, 0]
    assert {p["policy_id"] for p in policy_store.created} == _task_policy_ids("conv_prev")
    # Marked before the policies went on, so a later run can take them off again.
    assert conv_store.policy_marks[0] == "task_1"


@pytest.mark.asyncio
async def test_a_continued_session_with_its_own_policy_of_that_name_fails_the_run() -> None:
    conv_store = _ExistingConversationStore(_continued_session())
    policy_store = FakePolicyStore()
    policy_store.create(
        policy_id="pol_owner",
        session_id="conv_prev",
        name="ask",
        type="python",
        handler="omnigent.policies.builtins.safety.block_skills",
    )
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task(policies=_TASK_POLICIES)})

    launched = await _fire_once(
        _deps(
            store, conversation_store=conv_store, policy_store=policy_store, app_state=_POLICIES_ON
        )
    )

    assert launched == []
    [run] = store.runs
    assert (run["status"], run["error_code"]) == ("failed", "continued_session_policy_conflict")
    assert "'ask'" in run["error"]
    # The owner's policy stays, and none of the task's went on beside it.
    assert [p["policy_id"] for p in policy_store.created] == ["pol_owner"]


@pytest.mark.asyncio
async def test_a_task_without_policies_takes_its_earlier_ones_off_its_session() -> None:
    marked = _continued_session(labels={SCHEDULED_TASK_POLICIES_LABEL_KEY: "task_1"})
    conv_store = _ExistingConversationStore(marked)
    policy_store = FakePolicyStore()
    for policy in _TASK_POLICIES:
        policy_store.create(
            policy_id=task_policy_id("task_1", "conv_prev", policy.name),
            session_id="conv_prev",
            name=policy.name,
            type="python",
            handler=policy.handler,
        )
    policy_store.create(
        policy_id="pol_owner", session_id="conv_prev", name="mine", type="python", handler="h"
    )
    # The update that dropped them could not reach the session; the first run cannot either.
    policy_store.sync_failures = 1
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task()})
    deps = _deps(
        store, conversation_store=conv_store, policy_store=policy_store, app_state=_POLICIES_ON
    )

    # A policy too many only restricts, so the run goes on, and stays marked.
    assert len(await _fire_once(deps)) == 1
    assert len(policy_store.created) == 3
    assert conv_store.policy_marks == []

    assert len(await _fire_once(deps)) == 1
    assert [p["policy_id"] for p in policy_store.created] == ["pol_owner"]
    assert conv_store.policy_marks == [SCHEDULED_TASK_POLICIES_CLEARED]


@pytest.mark.asyncio
async def test_a_continued_session_no_task_set_policies_on_is_not_read() -> None:
    conv_store = _ExistingConversationStore(_continued_session())
    policy_store = FakePolicyStore()
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task()})

    await _fire_once(
        _deps(
            store, conversation_store=conv_store, policy_store=policy_store, app_state=_POLICIES_ON
        )
    )

    assert policy_store.sync_changes == []
    assert policy_store.session_reads == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("continued", [False, True], ids=["new_session", "continued_session"])
async def test_an_automation_with_policies_does_not_run_while_the_feature_is_off(
    continued: bool,
) -> None:
    conv_store = _ExistingConversationStore(_continued_session())
    policy_store = FakePolicyStore()
    task = (_continuing_task if continued else _task)(policies=_TASK_POLICIES)
    store = FakeScheduledTaskStore(rows={"task_1": task})

    launched = await _fire_once(
        _deps(store, conversation_store=conv_store, policy_store=policy_store)
    )

    # Refused before a session exists or a policy is read, not started without them.
    assert launched == []
    assert conv_store.created == []
    assert (policy_store.sync_changes, policy_store.session_reads) == ([], 0)
    [run] = store.runs
    assert (run["status"], run["error_code"]) == ("failed", "automation_policies_disabled")


@pytest.mark.asyncio
async def test_an_automation_that_dropped_its_policies_runs_while_the_feature_is_off() -> None:
    marked = _continued_session(labels={SCHEDULED_TASK_POLICIES_LABEL_KEY: "task_1"})
    conv_store = _ExistingConversationStore(marked)
    policy_store = FakePolicyStore()
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task()})

    launched = await _fire_once(
        _deps(store, conversation_store=conv_store, policy_store=policy_store)
    )

    # Its earlier policies stay on the session, unread, until the feature is back on.
    assert [conv.id for conv in launched] == ["conv_prev"]
    assert (policy_store.sync_changes, conv_store.policy_marks) == ([], [])


@pytest.mark.asyncio
@pytest.mark.parametrize("session_mode", ["new", "continue"])
async def test_max_cost_usd_attaches_cost_budget_policy(
    monkeypatch: pytest.MonkeyPatch, session_mode: str
) -> None:
    """The session has its budget before it can be bound for later runs."""
    policy_store = FakePolicyStore()
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(max_cost_usd=5.0, session_mode=session_mode)}
    )
    keep_first_session = fire_mod._keep_first_session
    caps_before_binding: list[list[str]] = []

    async def _keep_with_budget(
        deps: FireDeps, task: ScheduledTask, session_id: str, *, host_id: str | None
    ) -> bool:
        caps_before_binding.append([p.id for p in policy_store._live(session_id)])
        return await keep_first_session(deps, task, session_id, host_id=host_id)

    monkeypatch.setattr(fire_mod, "_keep_first_session", _keep_with_budget)

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(
        _deps(store, conversation_store=conv_store, policy_store=policy_store),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    assert len(conv_store.created) == 1
    assert len(policy_store.created) == 1
    pol = policy_store.created[0]
    assert pol["session_id"] == "conv_1"
    assert pol["handler"] == "omnigent.policies.builtins.cost.cost_budget"
    assert pol["factory_params"] == {"max_cost_usd": 5.0}
    assert pol["enabled"] is True
    assert caps_before_binding == [[pol["policy_id"]]]
    assert store.adopted == ([("task_1", "conv_1")] if session_mode == "continue" else [])
    assert store.runs[0]["status"] == "running"


@pytest.mark.asyncio
async def test_no_max_cost_usd_skips_policy_attachment() -> None:
    """When max_cost_usd is None, no policy is attached."""
    policy_store = FakePolicyStore()
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(max_cost_usd=None)})

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(
        _deps(store, conversation_store=conv_store, policy_store=policy_store),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    assert len(conv_store.created) == 1
    assert policy_store.created == []
    assert store.runs[0]["status"] == "running"


@pytest.mark.asyncio
@pytest.mark.parametrize("session_mode", ["new", "continue"])
async def test_no_policy_store_fails_the_capped_fire_closed(session_mode: str) -> None:
    """A capped fire with no policy store fails closed; it never runs uncapped."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(max_cost_usd=5.0, session_mode=session_mode)}
    )

    launched = await _fire_once(_deps(store, conversation_store=conv_store, policy_store=None))

    assert len(conv_store.created) == 1
    assert launched == []
    assert conv_store.deleted == ["conv_1"]
    assert store.adopted == []
    stored = store.get("task_1")
    assert stored is not None and stored.session_id is None
    [run] = store.runs
    assert (run["status"], run["error_code"]) == ("failed", "cost_budget_failed")
    assert run["conversation_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("session_mode", ["new", "continue"])
async def test_policy_create_failure_fails_the_capped_fire_closed(session_mode: str) -> None:
    """A capped fire whose budget write fails closes; it never runs uncapped."""
    policy_store = FakePolicyStore(fail_create=True)
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(max_cost_usd=5.0, session_mode=session_mode)}
    )

    launched = await _fire_once(
        _deps(store, conversation_store=conv_store, policy_store=policy_store)
    )

    assert len(conv_store.created) == 1
    assert launched == []
    assert conv_store.deleted == ["conv_1"]
    assert store.adopted == []
    stored = store.get("task_1")
    assert stored is not None and stored.session_id is None
    [run] = store.runs
    assert (run["status"], run["error_code"]) == ("failed", "cost_budget_failed")
    assert run["conversation_id"] is None


@pytest.mark.asyncio
@pytest.mark.parametrize("replace_budget", [False, True])
@pytest.mark.parametrize("max_cost_usd", [None, 5.0])
async def test_attach_cost_budget_without_a_policy_store(
    replace_budget: bool, max_cost_usd: float | None
) -> None:
    deps = _deps(FakeScheduledTaskStore(), policy_store=None)
    task = _task(max_cost_usd=max_cost_usd)

    if max_cost_usd is not None:
        with pytest.raises(fire_mod._BudgetNotSet, match="policy store is unavailable"):
            await fire_mod._attach_cost_budget(deps, task, "conv_1", replace=replace_budget)
    else:
        await fire_mod._attach_cost_budget(deps, task, "conv_1", replace=replace_budget)


class _DefaultPublicState:
    """Minimal ``app.state`` carrying only the default-public policy."""

    def __init__(self, policy: str) -> None:
        self.default_public_sessions = lambda: policy


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "policy,target,pinned_sandbox_host,expected_public",
    [
        ("off", "managed_sandbox", False, False),
        ("sandbox", "managed_sandbox", False, True),
        ("sandbox", "connected_host", False, False),
        # A task pinned to an existing sandbox host is a sandbox run too.
        ("sandbox", "connected_host", True, True),
        ("all", "connected_host", False, True),
    ],
)
async def test_fire_applies_default_public_policy(
    policy: str, target: str, pinned_sandbox_host: bool, expected_public: bool
) -> None:
    """A fired run takes the server's default-public grant like a UI-created session."""
    perm = FakePermissionStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(execution_target=target)})
    # A live host connection that authenticated with a managed launch token is
    # what marks a pinned host as a sandbox — not a persisted provider column.
    registry = FakeHostRegistry(
        online={"host_1"},
        sandbox_hosts={"host_1"} if pinned_sandbox_host else None,
    )
    deps = _deps(
        store,
        permission_store=perm,
        host_registry=registry,
        sandbox_config=_FakeSandboxConfig(managed_launch_supported=True),
    )
    deps.app_state = _DefaultPublicState(policy)

    async def _launch(conv: Any, task: Any) -> None:
        return None

    on_fire = build_on_fire(deps, launch_dispatch=_launch)
    await on_fire(0, "task_1")
    await _drain()

    public = [g for g in perm.grants if g[0] == RESERVED_USER_PUBLIC]
    assert bool(public) is expected_public
    if expected_public:
        assert public[0][2] == LEVEL_READ


@pytest.mark.asyncio
async def test_public_grant_failure_does_not_cancel_run() -> None:
    """Default-public access is decoration on top of the owner grant: if only the
    public grant fails, the run still dispatches (privately), not recorded failed."""
    perm = FakePermissionStore(fail_grant_users={RESERVED_USER_PUBLIC})
    store = FakeScheduledTaskStore(rows={"task_1": _task(execution_target="managed_sandbox")})
    deps = _deps(
        store,
        permission_store=perm,
        sandbox_config=_FakeSandboxConfig(managed_launch_supported=True),
    )
    deps.app_state = _DefaultPublicState("all")
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv)

    on_fire = build_on_fire(deps, launch_dispatch=_launch)
    await on_fire(0, "task_1")
    await _drain()

    # Owner grant landed, public grant did not, the run dispatched and recorded running.
    assert any(g[0] == RESERVED_USER_LOCAL for g in perm.grants)
    assert not any(g[0] == RESERVED_USER_PUBLIC for g in perm.grants)
    assert len(launched) == 1
    assert store.runs and store.runs[0]["status"] == "running"
    assert not any(r.get("error_code") == "owner_grant_failed" for r in store.runs)


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["grant", "list"])
async def test_a_failed_share_never_fails_the_run(failure: str) -> None:
    """Sharing a run with the automation's grantees is best-effort; the run still starts."""
    perm = FakePermissionStore(
        task_grantees=["alice@example.com", "bob@example.com"],
        fail_grant_users={"alice@example.com"},
    )
    if failure == "list":
        perm.list_for_scheduled_task = Mock(side_effect=RuntimeError("list failed"))
    store = FakeScheduledTaskStore(rows={"task_1": _task()})

    launched = await _fire_once(_deps(store, permission_store=perm))

    [conv] = launched
    shared = [g[0] for g in perm.grants if g[2] == LEVEL_READ]
    assert shared == ([] if failure == "list" else ["bob@example.com"])
    assert [(run["status"], run["conversation_id"]) for run in store.runs] == [
        ("running", conv.id)
    ]


# ── Continuing one session ───────────────────────────────────────────────────


class _ExistingConversationStore(FakeConversationStore):
    """Serves get_conversation from a fixed set of existing conversations."""

    def __init__(self, *conversations: _FakeConversation) -> None:
        super().__init__()
        self.existing = {conv.id: conv for conv in conversations}

    def get_conversation(self, conversation_id: str, **_: Any) -> _FakeConversation | None:
        return self.existing.get(conversation_id)

    def list_conversations(self, *, root_conversation_id: str, **_: Any) -> SimpleNamespace:
        tree = [
            c for c in self.existing.values() if c.root_conversation_id == root_conversation_id
        ]
        return SimpleNamespace(data=tree, has_more=False, last_id=None)


def _continuing_task(**overrides: Any) -> ScheduledTask:
    return _task(session_mode="continue", session_id="conv_prev", **overrides)


def _continued_session(**overrides: Any) -> _FakeConversation:
    """The session a continuing ``_task()`` sends to: same agent, host and workspace."""
    fields: dict[str, Any] = {
        "id": "conv_prev",
        "agent_id": "ag_1",
        "host_id": "host_1",
        "workspace": "/repo",
    }
    fields.update(overrides)
    return _FakeConversation(**fields)


async def _fire_once(deps: FireDeps) -> list[Any]:
    """Fire task_1 once and return the conversations the launch seam received."""
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv)

    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()
    return launched


@pytest.mark.asyncio
@pytest.mark.parametrize("notifications", [True, False])
@pytest.mark.parametrize("worktree", [False, True])
async def test_continue_sends_the_prompt_into_the_session(
    worktree: bool, notifications: bool
) -> None:
    from omnigent.server.routes._host_worktree import (
        WORKTREE_ROOT_LABEL_KEY,
        worktree_root_fingerprint,
    )

    session = _continued_session(
        terminal_launch_args=["--append-system-prompt=--dangerously-skip-permissions"]
    )
    if worktree:
        session.workspace = "/repo-worktrees/previous"
        session.git_branch = "previous"
        session.labels = {
            fire_mod.SCHEDULED_TASK_ORIGIN_LABEL_KEY: "task_1",
            WORKTREE_ROOT_LABEL_KEY: worktree_root_fingerprint(session.workspace),
            fire_mod.SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY: worktree_root_fingerprint("/repo"),
        }
    # The session's own mute disagrees with the task's switch, and the run keeps it.
    if notifications:
        session.labels = {**session.labels, muted_label_key(None): "1"}
    conv_store = _ExistingConversationStore(session)
    perm = FakePermissionStore()
    store = FakeScheduledTaskStore(
        rows={
            "task_1": _continuing_task(
                base_branch="HEAD" if worktree else None,
                notifications=notifications,
                permission_mode="auto",
            )
        }
    )

    launched = await _fire_once(_deps(store, conversation_store=conv_store, permission_store=perm))

    assert [conv.id for conv in launched] == ["conv_prev"]
    assert conv_store.created == []
    assert perm.grants == []
    assert store.adopted == []
    assert [(run["status"], run["conversation_id"]) for run in store.runs] == [
        ("succeeded", "conv_prev")
    ]
    written = [
        *conv_store.label_writes.values(),
        *(u.get("labels") or {} for u in conv_store.updated),
    ]
    assert not any(key.startswith(MUTED_LABEL_KEY) for labels in written for key in labels)


@pytest.mark.asyncio
async def test_continue_without_a_session_creates_one_and_keeps_it() -> None:
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(session_mode="continue")})

    launched = await _fire_once(_deps(store, conversation_store=conv_store))

    # The session is recorded on the task before it is created, under that id.
    [(task_id, session_id)] = store.adopted
    assert task_id == "task_1"
    assert [conv.id for conv in launched] == [session_id]


@pytest.mark.asyncio
async def test_an_unpinned_first_run_pins_the_host_its_session_runs_on() -> None:
    """The session cannot move, so later runs must route to the host it was created on."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(
        rows={
            "task_1": _task(
                session_mode="continue",
                user_id="alice@example.com",
                host_id=None,
                workspace="/repo",
            )
        }
    )

    await _fire_once(
        _deps(
            store,
            conversation_store=conv_store,
            host_store=FakeHostStore({"host_9": _FakeHost("host_9", "alice@example.com")}),
            host_registry=FakeHostRegistry(online={"host_9"}),
        )
    )

    assert conv_store.created[0]["host_id"] == "host_9"
    assert store.adopted_hosts == ["host_9"]


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True])
async def test_a_first_run_whose_session_record_fails_never_runs_unbound(committed: bool) -> None:
    """Running anyway would put this run's work in a session later runs never see."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(session_mode="continue")})
    store.adopt_error = RuntimeError("connection reset")
    store.adopt_commits = committed

    launched = await _fire_once(_deps(store, conversation_store=conv_store))

    if committed:
        # The write landed before the error, so the session is the task's.
        assert [conv.id for conv in launched] == ["conv_1"]
        assert conv_store.deleted == []
    else:
        assert launched == []
        assert conv_store.deleted == ["conv_1"]
        assert [(run["status"], run["error_code"]) for run in store.runs] == [
            ("failed", "session_record_failed")
        ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change,error_code",
    [
        ("none", None),
        ("reset", "session_record_failed"),
        ("deleted", "session_record_failed"),
        ("new_mode", "session_record_failed"),
        ("read_failed", "session_record_failed"),
        ("incompatible", "continued_session_incompatible"),
    ],
)
async def test_a_first_run_reuses_the_winning_session_if_still_available(
    monkeypatch: pytest.MonkeyPatch, change: str, error_code: str | None
) -> None:
    conv_store = _ExistingConversationStore(
        _continued_session(workspace="/different" if change == "incompatible" else "/repo")
    )
    task = _task(session_mode="continue")
    store = FakeScheduledTaskStore(rows={"task_1": task})
    store.adopt_outcome = "taken"
    adopt = store.adopt_session

    def record_winner(*args: Any, **kwargs: Any) -> str:
        outcome = adopt(*args, **kwargs)
        store._rows[task.id] = replace(
            task,
            session_id=None if change == "reset" else "conv_prev",
            session_mode="new" if change == "new_mode" else "continue",
            state="deleted" if change == "deleted" else task.state,
        )
        if change == "read_failed":
            monkeypatch.setattr(store, "get", Mock(side_effect=RuntimeError("read failed")))
        return outcome

    monkeypatch.setattr(store, "adopt_session", record_winner)

    launched = await _fire_once(_deps(store, conversation_store=conv_store))

    assert [conv.id for conv in launched] == ([] if error_code else ["conv_prev"])
    assert conv_store.deleted == ["conv_1"]
    assert [(run["status"], run["error_code"]) for run in store.runs] == [
        ("failed" if error_code else "succeeded", error_code)
    ]


@pytest.mark.asyncio
async def test_a_first_run_on_an_edited_task_runs_without_keeping_its_session() -> None:
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(session_mode="continue")})
    store.adopt_outcome = "stale"

    launched = await _fire_once(_deps(store, conversation_store=conv_store))

    assert store.adopted == [("task_1", "conv_1")]
    assert [conv.id for conv in launched] == ["conv_1"]
    assert conv_store.deleted == []
    assert [run["status"] for run in store.runs] == ["running"]


@pytest.mark.asyncio
async def test_a_first_run_that_cannot_create_its_session_records_none() -> None:
    """A session is recorded only once it exists, so a failed create leaves nothing to undo."""
    conv_store = FakeConversationStore(fail_create=True)
    store = FakeScheduledTaskStore(rows={"task_1": _task(session_mode="continue")})

    await _fire_once(_deps(store, conversation_store=conv_store))

    assert store.adopted == []
    assert [(run["status"], run["error_code"]) for run in store.runs] == [
        ("failed", "session_create_failed")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("worktree", [False, True])
async def test_a_first_run_whose_owner_grant_fails_records_no_session(
    monkeypatch: pytest.MonkeyPatch, worktree: bool
) -> None:
    """A session is recorded only once its owner can use it, so the next run starts another."""
    from omnigent.server.routes import _host_worktree
    from omnigent.server.routes._sessions import helpers

    store = FakeScheduledTaskStore(
        rows={"task_1": _task(session_mode="continue", base_branch="HEAD" if worktree else None)}
    )
    conv_store = FakeConversationStore()
    monkeypatch.setattr(
        _host_worktree,
        "create_worktree_on_host",
        AsyncMock(return_value=_host_worktree.CreatedWorktree("/repo-worktrees/new", "new")),
    )
    remove = AsyncMock()
    monkeypatch.setattr(helpers, "_remove_session_worktree_best_effort", remove)
    await _fire_once(
        _deps(
            store,
            conversation_store=conv_store,
            host_registry=FakeHostRegistry({"host_1"}),
            permission_store=FakePermissionStore(fail_grant=True),
        )
    )
    assert conv_store.deleted == ["conv_1"]
    assert remove.await_count == int(worktree)
    if worktree:
        assert remove.call_args.kwargs["worktree_path"] == "/repo-worktrees/new"
        assert remove.call_args.kwargs["delete_branch"] is True

    assert store.adopted == []
    assert [(run["status"], run["error_code"]) for run in store.runs] == [
        ("failed", "owner_grant_failed")
    ]


@pytest.mark.asyncio
async def test_new_session_mode_never_keeps_the_session() -> None:
    store = FakeScheduledTaskStore(rows={"task_1": _task()})

    launched = await _fire_once(_deps(store))

    assert [conv.id for conv in launched] == ["conv_1"]
    assert store.adopted == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("existing", "task_overrides", "error_code"),
    [
        (_continued_session(archived=True), {}, "continued_session_archived"),
        (
            _continued_session(parent_conversation_id="conv_root"),
            {},
            "continued_session_incompatible",
        ),
        (_continued_session(agent_id="ag_other"), {}, "continued_session_incompatible"),
        (_continued_session(), {"base_branch": "HEAD"}, "continued_session_incompatible"),
        # A reused session keeps its own mode, so one switched to a mode that skips
        # approval must not take prompts from a task that selected a mode asking for it.
        (
            _continued_session(
                labels={"omnigent.claude_native.permission_mode": "bypassPermissions"}
            ),
            {"permission_mode": "auto"},
            "permission_mode_not_allowed",
        ),
        # Codex's full bypass, as spec-derived launch args emit it, with no label.
        (
            _continued_session(
                terminal_launch_args=["--dangerously-bypass-approvals-and-sandbox"]
            ),
            {"permission_mode": "auto"},
            "permission_mode_not_allowed",
        ),
        # Launch flags that skip approval, including a prompt value that looks like a separator.
        *(
            (
                _continued_session(terminal_launch_args=launch_args),
                {"permission_mode": "auto"},
                "permission_mode_not_allowed",
            )
            for launch_args in (
                ["--permission-mode=bypassPermissions"],
                ["--ask-for-approval=never"],
                ["--append-system-prompt", "--", "--permission-mode", "bypassPermissions"],
            )
        ),
        (
            _continued_session(
                git_branch="main",
                labels={
                    fire_mod.SCHEDULED_TASK_ORIGIN_LABEL_KEY: "task_1",
                    fire_mod.SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY: worktree_root_fingerprint(
                        "/repo"
                    ),
                },
            ),
            {"base_branch": "HEAD"},
            "continued_session_incompatible",
        ),
        (
            _continued_session(
                git_branch="worktree-test",
                workspace="/repo-worktrees/test",
                labels={
                    fire_mod.SCHEDULED_TASK_ORIGIN_LABEL_KEY: "task_1",
                    fire_mod.SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY: worktree_root_fingerprint(
                        "/other"
                    ),
                    WORKTREE_ROOT_LABEL_KEY: worktree_root_fingerprint("/repo-worktrees/test"),
                },
            ),
            {"base_branch": "HEAD"},
            "continued_session_incompatible",
        ),
        (
            _continued_session(
                git_branch="worktree-test",
                workspace="/repo-worktrees/test",
                host_id="host_2",
                labels={
                    fire_mod.SCHEDULED_TASK_ORIGIN_LABEL_KEY: "task_1",
                    fire_mod.SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY: worktree_root_fingerprint(
                        "/repo"
                    ),
                    WORKTREE_ROOT_LABEL_KEY: worktree_root_fingerprint("/repo-worktrees/test"),
                },
            ),
            {"base_branch": "HEAD"},
            "continued_session_incompatible",
        ),
        (
            _continued_session(
                git_branch="worktree-test",
                workspace="/repo-worktrees/test",
                labels={
                    fire_mod.SCHEDULED_TASK_ORIGIN_LABEL_KEY: "another_task",
                    fire_mod.SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY: worktree_root_fingerprint(
                        "/repo"
                    ),
                    WORKTREE_ROOT_LABEL_KEY: worktree_root_fingerprint("/repo-worktrees/test"),
                },
            ),
            {"base_branch": "HEAD"},
            "continued_session_incompatible",
        ),
        (_continued_session(host_id="host_2"), {}, "continued_session_incompatible"),
        (_continued_session(workspace="/elsewhere"), {}, "continued_session_incompatible"),
        (
            _continued_session(host_id="host_sandbox"),
            {"host_id": None, "workspace": None},
            "continued_session_incompatible",
        ),
        # A local session has no host; a sandbox task must not run in it.
        (
            _continued_session(host_id=None, workspace=None),
            {
                "id": "5a1d0c9e8b7f4a3d2c1b0a9f8e7d6c5b",
                "execution_target": "managed_sandbox",
                "host_id": None,
                "workspace": None,
            },
            "continued_session_incompatible",
        ),
    ],
)
async def test_continue_never_replaces_an_unusable_session(
    existing: _FakeConversation | None, task_overrides: dict[str, Any], error_code: str
) -> None:
    conv_store = _ExistingConversationStore(*([existing] if existing else []))
    host_store = FakeHostStore(
        {"host_sandbox": _FakeHost("host_sandbox", "local", sandbox_provider="modal")}
    )
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task(**task_overrides)})

    launched = await _fire_once(_deps(store, conversation_store=conv_store, host_store=host_store))

    assert launched == []
    assert conv_store.created == []
    assert [(run["status"], run["error_code"]) for run in store.runs] == [("failed", error_code)]
    assert "start a new session" in store.runs[0]["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task_mode", "session"),
    [
        (
            "bypassPermissions",
            _continued_session(
                labels={"omnigent.claude_native.permission_mode": "bypassPermissions"}
            ),
        ),
        (
            "full-access",
            _continued_session(
                terminal_launch_args=[
                    "--sandbox",
                    "danger-full-access",
                    "--ask-for-approval",
                    "never",
                ]
            ),
        ),
        # Any approval-skipping selection opts in; it is not a ceiling on the session's mode.
        (
            "dontAsk",
            _continued_session(
                labels={"omnigent.claude_native.permission_mode": "bypassPermissions"}
            ),
        ),
        ("full-access", _continued_session(labels={CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"})),
        # A task without a mode, such as a reminder, wakes the session in its own mode.
        (
            None,
            _continued_session(
                labels={"omnigent.claude_native.permission_mode": "bypassPermissions"}
            ),
        ),
        (
            None,
            _continued_session(
                terminal_launch_args=["--dangerously-bypass-approvals-and-sandbox"]
            ),
        ),
    ],
)
async def test_continue_accepts_a_session_whose_mode_skips_approval(
    task_mode: str | None, session: _FakeConversation
) -> None:
    """A task selecting no mode, or one skipping approval, keeps sending into such a session."""
    conv_store = _ExistingConversationStore(session)
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task(permission_mode=task_mode)})

    launched = await _fire_once(_deps(store, conversation_store=conv_store))

    assert [conv.id for conv in launched] == ["conv_prev"]
    assert [run["status"] for run in store.runs] == ["succeeded"]


@pytest.mark.asyncio
async def test_continue_starts_a_new_session_when_the_old_one_was_deleted() -> None:
    """The owner deleted the session between runs: the task starts and keeps a fresh one."""
    conv_store = _ExistingConversationStore()  # conv_prev is gone
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task()})

    launched = await _fire_once(_deps(store, conversation_store=conv_store))

    assert store.released == [("task_1", "conv_prev")]
    [(task_id, new_session_id)] = store.adopted
    assert task_id == "task_1"
    assert new_session_id != "conv_prev"
    assert [conv.id for conv in launched] == [new_session_id]
    assert [run["status"] for run in store.runs] == ["running"]
    assert store.runs[0].get("error_code") is None


@pytest.mark.asyncio
@pytest.mark.parametrize("scoped", [False, True])
async def test_a_one_time_task_fails_instead_of_replacing_its_deleted_session(scoped) -> None:
    """A reminder belongs to its session: with the session gone, nothing runs elsewhere."""
    conv_store = _ExistingConversationStore()  # conv_prev is gone
    reminder = _continuing_task(
        rrule="FREQ=YEARLY;BYMONTH=11;BYMONTHDAY=12;BYHOUR=23;BYMINUTE=0;BYSECOND=0;COUNT=1"
    )
    if scoped:
        reminder = _continuing_task()
    store = FakeScheduledTaskStore(rows={"task_1": reminder})

    if scoped:
        launched = []

        async def launch(conv, task):
            launched.append(conv)

        run_now = build_run_now(
            _deps(store, conversation_store=conv_store), launch_dispatch=launch
        )
        assert await run_now(0, "task_1", authorized_session_id=reminder.session_id)
        await _drain()
    else:
        launched = await _fire_once(_deps(store, conversation_store=conv_store))

    assert launched == []
    assert conv_store.created == []
    assert store.released == []
    assert store.adopted == []
    assert [(run["status"], run.get("error_code")) for run in store.runs] == [
        ("failed", "continued_session_missing")
    ]
    # It has no next run, so the hint for recurring tasks would mislead.
    if not scoped:
        assert "next run" not in store.runs[0]["error"]
        assert "set a new reminder" in store.runs[0]["error"]


@pytest.mark.asyncio
async def test_continue_follows_a_replacement_another_run_recorded_first() -> None:
    """Two runs find the session gone; the loser continues the winner's new session."""
    conv_store = _ExistingConversationStore(_continued_session(id="conv_new"))
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task()})

    def release_after_a_competing_run(task_id: str, session_id: str) -> bool:
        # The competing run released conv_prev and recorded conv_new before this one.
        store._rows["task_1"] = replace(store._rows["task_1"], session_id="conv_new")
        return False

    store.release_session = release_after_a_competing_run  # type: ignore[method-assign]

    launched = await _fire_once(_deps(store, conversation_store=conv_store))

    assert store.adopted == []
    assert conv_store.created == []
    assert [conv.id for conv in launched] == ["conv_new"]
    assert [(run["status"], run["conversation_id"]) for run in store.runs] == [
        ("succeeded", "conv_new")
    ]


_SANDBOX_TASK_ID = "5a1d0c9e8b7f4a3d2c1b0a9f8e7d6c5b"


def _sandbox_continue_task(**overrides: Any) -> ScheduledTask:
    """A continue task that runs in a sandbox, with a real id for its host id."""
    fields: dict[str, Any] = {
        "id": _SANDBOX_TASK_ID,
        "execution_target": "managed_sandbox",
        "host_id": None,
        "workspace": None,
        "session_mode": "continue",
    }
    fields.update(overrides)
    return _task(**fields)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host", "origin", "error_code"),
    [
        ("own", None, None),
        ("other", None, "continued_session_incompatible"),
        # Hostless: only the task's own first session, still provisioning its sandbox.
        (None, "task", None),
        (None, None, "continued_session_incompatible"),
        (None, "another task", "continued_session_incompatible"),
    ],
)
async def test_a_sandbox_task_continues_only_a_session_on_its_own_host(
    host: str | None, origin: str | None, error_code: str | None
) -> None:
    """A session on another sandbox is unreachable from the replica that runs the task,
    and a hostless one would run outside any sandbox."""
    task = _sandbox_continue_task(session_id="conv_prev")
    host_id = {
        "own": continued_sandbox_host_id(task.id, task.workspace_id),
        "other": "host_box",
        None: None,
    }[host]
    hosts = FakeHostStore(
        {host_id: _FakeHost(host_id, "local", sandbox_provider="agent_sandbox")} if host_id else {}
    )
    labels = (
        {}
        if origin is None
        else {fire_mod.SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id if origin == "task" else "task_2"}
    )

    problem = await fire_mod.continued_session_problem(
        task,
        _continued_session(host_id=host_id, workspace="/sandbox/ws", labels=labels),
        host_store=hosts,
        permission_store=None,
    )

    assert (problem[1] if problem is not None else None) == error_code


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("host_exists", "repository"),
    [(False, None), (True, None), (True, "https://github.com/example/runtime")],
)
async def test_a_sandbox_continue_tasks_first_run_uses_the_tasks_own_host(
    monkeypatch: pytest.MonkeyPatch, host_exists: bool, repository: str | None
) -> None:
    """An existing host, left by a reset session, gets a new sandbox, not a second host row."""
    from omnigent.server.managed_hosts import REQUESTED_HOST_ID_LABEL_KEY, ManagedLaunchTracker
    from omnigent.server.routes import sessions

    task = _sandbox_continue_task(
        workspace=repository,
        last_run_conversation_id="conv_prev" if repository else None,
    )
    own = continued_sandbox_host_id(task.id, task.workspace_id)
    existing = _FakeHost(own, "local", sandbox_provider="agent_sandbox")

    async def launch(**kwargs: Any) -> None:
        kwargs["tracker"].finish(kwargs["session_id"])

    managed_launch = AsyncMock(side_effect=launch)
    monkeypatch.setattr(sessions, "_run_managed_launch", managed_launch)
    conv_store = _ExistingConversationStore()
    if repository:
        earlier = _continued_session(
            host_id=own,
            workspace="/sandbox/ws",
            labels=fire_mod.managed_repo_labels(["https://github.com/example/universe"]),
        )
        conv_store.existing[earlier.id] = earlier
    store = FakeScheduledTaskStore(rows={"task_1": task})
    on_fire = build_on_fire(
        _deps(
            store,
            conversation_store=conv_store,
            host_store=FakeHostStore({own: existing} if host_exists else {}),
            sandbox_config=_managed_sandbox_config(),
            managed_launches=ManagedLaunchTracker(),
            startup_inputs=FakeStartupInputs(),
        )
    )

    await on_fire(0, "task_1")
    await _drain()
    await _drain_managed_launches()

    [call] = managed_launch.await_args_list
    assert [repo.url for repo in call.kwargs["repos"]] == ([repository] if repository else [])
    assert call.kwargs["host_id"] == own
    assert call.kwargs["relaunch_host"] is (existing if host_exists else None)
    # A relaunch keeps routing the sandbox by the task's host id.
    assert conv_store.created[0]["labels"][REQUESTED_HOST_ID_LABEL_KEY] == own
    assert [run["status"] for run in store.runs] == ["running"]


@pytest.mark.asyncio
async def test_a_sandbox_task_whose_session_was_deleted_starts_a_new_one_on_its_own_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the session gone, no earlier workspace is known, so the sandbox host the task
    left behind is relaunched under the task's own host id."""
    from omnigent.server.managed_hosts import REQUESTED_HOST_ID_LABEL_KEY, ManagedLaunchTracker
    from omnigent.server.routes import sessions

    task = _sandbox_continue_task(session_id="conv_prev", last_run_conversation_id="conv_prev")
    own = continued_sandbox_host_id(task.id, task.workspace_id)
    existing = _FakeHost(own, "local", sandbox_provider="agent_sandbox")

    async def launch(**kwargs: Any) -> None:
        kwargs["tracker"].finish(kwargs["session_id"])

    managed_launch = AsyncMock(side_effect=launch)
    monkeypatch.setattr(sessions, "_run_managed_launch", managed_launch)
    conv_store = _ExistingConversationStore()  # conv_prev was deleted
    store = FakeScheduledTaskStore(rows={"task_1": task})
    on_fire = build_on_fire(
        _deps(
            store,
            conversation_store=conv_store,
            host_store=FakeHostStore({own: existing}),
            sandbox_config=_managed_sandbox_config(),
            managed_launches=ManagedLaunchTracker(),
            startup_inputs=FakeStartupInputs(),
        )
    )

    await on_fire(0, "task_1")
    await _drain()
    await _drain_managed_launches()

    assert store.released == [(task.id, "conv_prev")]
    [(task_id, new_session_id)] = store.adopted
    assert task_id == task.id
    assert new_session_id != "conv_prev"
    [call] = managed_launch.await_args_list
    assert call.kwargs["host_id"] == own
    assert call.kwargs["relaunch_host"] is existing
    assert conv_store.created[0]["labels"][REQUESTED_HOST_ID_LABEL_KEY] == own
    assert [run["status"] for run in store.runs] == ["running"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("startup", "creating_run", "change", "released"),
    [
        ("failed", None, None, True),
        ("failed", "failed", None, True),
        # Its run, on any replica, is still tearing the sandbox down after the
        # registration timeout.
        ("failed", "starting", None, False),
        ("pending", None, None, False),
        ("failed", None, "archived", False),
        ("failed", None, "bound", False),
        ("failed", None, "connected_host", False),
        # A failed move also leaves a session hostless, after it ran elsewhere.
        ("failed", None, "moved", False),
    ],
)
async def test_only_a_sandbox_session_whose_launch_failed_unbound_is_replaced(
    startup: str, creating_run: str | None, change: str | None, released: bool
) -> None:
    """Nothing ran in it; a session that started, or that the owner changed, is kept."""
    from omnigent.server.managed_hosts import new_move_claim
    from omnigent.server.startup_inputs import STARTUP_LABEL, STARTUP_SETTLED_BY_LABEL

    task = _sandbox_continue_task(session_id="conv_prev")
    labels = {fire_mod.SCHEDULED_TASK_ORIGIN_LABEL_KEY: task.id, STARTUP_LABEL: startup}
    if change == "moved":
        labels[STARTUP_SETTLED_BY_LABEL] = new_move_claim()
    if change == "connected_host":
        task = replace(task, execution_target="connected_host")
    own = continued_sandbox_host_id(task.id, task.workspace_id)
    session = _continued_session(
        host_id=own if change == "bound" else None,
        workspace=None,
        archived=change == "archived",
        labels=labels,
    )
    store = FakeScheduledTaskStore(rows={"task_1": task})
    if creating_run is not None:
        store.runs.append(
            {"run_id": "run_prev", "status": creating_run, "conversation_id": "conv_prev"}
        )
    deps = _deps(store, conversation_store=_ExistingConversationStore(session))

    continued = await fire_mod._release_replaceable_session(deps, task)

    assert store.released == ([(task.id, "conv_prev")] if released else [])
    assert continued.session_id == (None if released else "conv_prev")
    assert deps.conversation_store.deleted == (["conv_prev"] if released else [])


@pytest.mark.asyncio
@pytest.mark.parametrize("path", ["joins", "relaunches"])
async def test_a_run_on_the_tasks_existing_sandbox_keeps_its_providers_mcp_labels(
    monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    """The task's sandbox stays on the provider it was launched on, not today's default."""
    from omnigent.server.routes import sessions

    joins = path == "joins"
    task = _sandbox_continue_task(
        last_run_conversation_id="conv_prev" if joins else None, mcp_services=("slack",)
    )
    own = continued_sandbox_host_id(task.id, task.workspace_id)
    conv_store = _ExistingConversationStore(
        _continued_session(host_id=own, workspace="/sandbox/ws", labels={})
    )
    monkeypatch.setattr(sessions, "_run_managed_launch", AsyncMock())
    store = FakeScheduledTaskStore(rows={"task_1": task})
    hosts = FakeHostStore({own: _FakeHost(own, "local", sandbox_provider="older")})
    # The default moved to "box" after the task's sandbox was launched on "older".
    deployment = _FakeSandboxConfig(
        mcp_selection=_ListLabelSelection("box.mcp"),
        others={"older": _ListLabelSelection("older.mcp")},
    )

    await _fire_once(
        _deps(store, conversation_store=conv_store, host_store=hosts, sandbox_config=deployment)
    )

    [created] = conv_store.created
    if joins:
        assert created["host_id"] == own
    assert created["labels"]["older.mcp"] == '["slack"]'
    assert "box.mcp" not in created["labels"]


@pytest.mark.asyncio
@pytest.mark.parametrize("repository", [None, "https://github.com/example/runtime"])
async def test_a_new_session_joins_the_tasks_sandbox_in_an_earlier_sessions_workspace(
    monkeypatch: pytest.MonkeyPatch,
    repository: str | None,
) -> None:
    """After a reset, the next session runs on the same sandbox, woken like a user message."""
    from omnigent.server.routes import sessions

    task = _sandbox_continue_task(last_run_conversation_id="conv_prev", workspace=repository)
    own = continued_sandbox_host_id(task.id, task.workspace_id)
    conv_store = _ExistingConversationStore(
        _continued_session(
            host_id=own,
            workspace="/sandbox/ws",
            labels=fire_mod.managed_repo_labels([repository] if repository else []),
        )
    )
    managed_launch = AsyncMock()
    monkeypatch.setattr(sessions, "_run_managed_launch", managed_launch)
    store = FakeScheduledTaskStore(rows={"task_1": task})
    hosts = FakeHostStore({own: _FakeHost(own, "local", sandbox_provider="agent_sandbox")})

    launched = await _fire_once(
        _deps(
            store,
            conversation_store=conv_store,
            host_store=hosts,
            sandbox_config=_FakeSandboxConfig(),
        )
    )

    [created] = conv_store.created
    assert (created["host_id"], created["workspace"]) == (own, "/sandbox/ws")
    assert [conv.host_id for conv in launched] == [own]
    managed_launch.assert_not_awaited()
    assert [run["status"] for run in store.runs] == ["running"]

    assert fire_mod.read_managed_repo_workspaces(created["labels"]) == (
        [repository] if repository else []
    )
    if repository:
        changed = replace(task, workspace="https://github.com/example/other")
        deps = _deps(store, conversation_store=conv_store, host_store=hosts)
        assert await fire_mod._continued_host_binding(deps, changed) is None
        problem = await fire_mod.continued_session_problem(
            task,
            _continued_session(host_id=own, workspace="/sandbox/ws", labels=created["labels"]),
            host_store=hosts,
            permission_store=None,
        )
        assert problem is None
        problem = await fire_mod.continued_session_problem(
            changed,
            _continued_session(host_id=own, workspace="/sandbox/ws", labels=created["labels"]),
            host_store=hosts,
            permission_store=None,
        )
        assert problem is not None
        assert problem[1] == "continued_session_incompatible"


@pytest.mark.asyncio
async def test_continue_fails_when_the_owner_no_longer_owns_the_session() -> None:
    conv_store = _ExistingConversationStore(_continued_session())
    perm = FakePermissionStore()
    perm.unowned.add("conv_prev")
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task()})

    launched = await _fire_once(_deps(store, conversation_store=conv_store, permission_store=perm))

    assert launched == []
    assert [(run["status"], run["error_code"]) for run in store.runs] == [
        ("failed", "continued_session_forbidden")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("error_code", "error_message", "context_full"),
    [
        ("context_length_exceeded", "Context limit reached", True),
        # A gateway's request-size rejection is shown to the owner as a full context.
        (
            "native_turn_error",
            "API Error: 400 Request size exceeds the maximum allowed limit",
            True,
        ),
        ("native_turn_error", "Not logged in", False),
        # Cleared labels: the session's next turn started.
        ("", "", False),
    ],
    ids=["overflow", "request-size", "other-error", "cleared"],
)
async def test_continue_sends_nothing_while_the_session_context_is_full(
    error_code: str, error_message: str, context_full: bool
) -> None:
    """A session whose last turn overflowed its context window gets no further prompt."""
    conv_store = _ExistingConversationStore(
        _continued_session(
            labels={
                "omnigent.last_task_error_code": error_code,
                "omnigent.last_task_error_message": error_message,
            }
        )
    )
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task()})

    launched = await _fire_once(_deps(store, conversation_store=conv_store))

    [run] = store.runs
    if context_full:
        assert launched == []
        assert (run["status"], run["error_code"]) == ("failed", CONTEXT_FULL_ERROR_CODE)
        assert "/compact" in run["error"]
    else:
        assert [conv.id for conv in launched] == ["conv_prev"]
        assert run["status"] == "succeeded"


def _running_run(fired_at: int) -> ScheduledTaskRun:
    return ScheduledTaskRun(
        id="run_prev",
        scheduled_task_id="task_1",
        status="running",
        scheduled_at=fired_at,
        conversation_id="conv_prev",
        fired_at=fired_at,
    )


@pytest.mark.asyncio
async def test_continue_records_the_run_once_the_prompt_is_delivered() -> None:
    """The run does not wait for the turn, so a failed send leaves no run claiming success."""
    conv_store = _ExistingConversationStore(_continued_session())
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task()})
    runs_at_dispatch: list[tuple[str, str]] = []

    async def _launch(conv: Any, task: Any) -> None:
        runs_at_dispatch.extend((run["status"], run["conversation_id"]) for run in store.runs)

    await build_on_fire(_deps(store, conversation_store=conv_store), launch_dispatch=_launch)(
        0, "task_1"
    )
    await _drain()

    assert runs_at_dispatch == []
    assert [(run["status"], run["conversation_id"]) for run in store.runs] == [
        ("succeeded", "conv_prev")
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("continued", [False, True])
async def test_a_legacy_fire_names_its_run_on_the_session_before_sending(continued: bool) -> None:
    """Legacy timers write the run row only after dispatch, so its ID is chosen first.

    A new session is created with the label; a continued one gets it just before
    the prompt goes in. Either way it names the row the fire then writes.
    """
    from omnigent.stores.conversation_store import (
        SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY,
        SCHEDULED_TASK_RUN_LABEL_KEY,
    )

    if continued:
        conv_store: Any = _ExistingConversationStore(_continued_session())
        store = FakeScheduledTaskStore(rows={"task_1": _continuing_task()})
    else:
        conv_store = FakeConversationStore()
        store = FakeScheduledTaskStore(rows={"task_1": _task()})
    at_dispatch: list[tuple[str | None, int]] = []

    async def _launch(conv: Any, task: Any) -> None:
        at_dispatch.append((conv.labels.get(SCHEDULED_TASK_RUN_LABEL_KEY), len(store.runs)))

    await build_on_fire(_deps(store, conversation_store=conv_store), launch_dispatch=_launch)(
        0, "task_1"
    )
    await _drain()

    [run] = store.runs
    assert at_dispatch == [(run["run_id"], 0)]
    if continued:
        assert conv_store.label_writes["conv_prev"] == {
            SCHEDULED_TASK_RUN_LABEL_KEY: run["run_id"]
        }
    else:
        assert conv_store.created[0]["labels"][SCHEDULED_TASK_RUN_LABEL_KEY] == run["run_id"]
        assert (
            conv_store.created[0]["labels"][SCHEDULED_TASK_INITIAL_RUN_LABEL_KEY] == run["run_id"]
        )


@pytest.mark.asyncio
async def test_a_continued_session_that_cannot_be_stamped_records_a_failed_run() -> None:
    """Without the label, the journal entries could land on another run, so nothing is sent."""
    conv_store = _ExistingConversationStore(_continued_session())
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task()})

    def _fail(conversation_id: str, key: str, value: str) -> str | None:
        raise RuntimeError("database unavailable")

    conv_store.swap_label = _fail  # type: ignore[method-assign]
    launched: list[str] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv.id)

    await build_on_fire(_deps(store, conversation_store=conv_store), launch_dispatch=_launch)(
        0, "task_1"
    )
    await _drain()

    assert launched == []
    [run] = store.runs
    assert (run["status"], run["error_code"]) == ("failed", "launch_failed")


@pytest.mark.parametrize(
    "failure",
    [
        "before_send",
        "while_sending",
        "after_a_later_stamp",
        "after_an_earlier_stamp",
        "cancelled_before_send",
        "cancelled_while_stamping",
        "two_before_send_first_fails_first",
        "two_before_send_last_fails_first",
        "settlement_failure",
        "abandoned_pending",
    ],
)
async def test_a_continued_dispatch_that_fails_keeps_the_label_honest(
    monkeypatch: pytest.MonkeyPatch, db_uri: str, failure: str
) -> None:
    """A prompt that never went in gives attribution back to the run still working.

    Run A is still working in the session when run B's dispatch fails. If B's
    prompt was never sent, what A records afterwards must land on A, so the
    label goes back to A, also when B's fire is cancelled. Once sending began
    the prompt may have gone in, so B keeps it. Another run C's stamp is never
    lost: not one written after B's, nor one written after B checked the session
    but before B's stamp. If both later dispatches fail before sending, A gets
    the label back regardless of which failure settles first.
    """
    from omnigent.stores.conversation_store import SCHEDULED_TASK_RUN_LABEL_KEY
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    real = SqlAlchemyConversationStore(db_uri)
    session_id = real.create_conversation().id
    run_a, run_c = "a" * 32, "c" * 32
    real.set_labels(session_id, {SCHEDULED_TASK_RUN_LABEL_KEY: run_a})
    stamp_entered, stamp_released = threading.Event(), threading.Event()

    class _Conversations(_ExistingConversationStore):
        """The continued session's checks read the fake; its labels live in the database."""

        def get_conversation(self, conversation_id: str) -> _FakeConversation | None:
            conv = super().get_conversation(conversation_id)
            if conv is not None:
                conv.labels = dict(real.get_conversation(conversation_id).labels)
            return conv

        def update_scheduled_run_label(
            self, conversation_id: str, run_id: str, *, action: Any
        ) -> None:
            if action != "begin" and failure in {"settlement_failure", "abandoned_pending"}:
                raise RuntimeError("settlement storage unavailable")
            if action == "begin":
                if failure == "after_an_earlier_stamp":
                    real.set_labels(conversation_id, {SCHEDULED_TASK_RUN_LABEL_KEY: run_c})
                elif failure == "cancelled_while_stamping":
                    stamp_entered.set()
                    assert stamp_released.wait(10)
            SqlAlchemyConversationStore(db_uri).update_scheduled_run_label(
                conversation_id, run_id, action=action
            )

    overlapping = failure.startswith("two_before_send")
    entered = {task_id: asyncio.Event() for task_id in ("task_1", "task_2")}
    released = {task_id: asyncio.Event() for task_id in entered}
    tasks = {"task_1": _task(session_mode="continue", session_id=session_id)}
    if overlapping:
        tasks["task_2"] = _task(id="task_2", session_mode="continue", session_id=session_id)
    store = FakeScheduledTaskStore(rows=tasks)
    sent: list[str] = []

    async def _runner_start(conv_id: str, *args: Any) -> None:
        if failure == "after_a_later_stamp":
            real.set_labels(conv_id, {SCHEDULED_TASK_RUN_LABEL_KEY: run_c})
        if failure == "cancelled_before_send":
            raise asyncio.CancelledError
        if failure != "while_sending":
            raise RuntimeError("runner never came up")

    async def _runner_send(conv_id: str, *args: Any, **kwargs: Any) -> Any:
        sent.append(conv_id)
        raise RuntimeError("the runner dropped the connection")

    import omnigent.server.routes.sessions as sessions_routes

    monkeypatch.setattr(sessions_routes, "_ensure_runner_session_initialized", _runner_start)
    monkeypatch.setattr(sessions_routes, "_dispatch_session_event_to_runner", _runner_send)
    deps = _deps(store, conversation_store=_Conversations(_continued_session(id=session_id)))

    async def _launch(conv: Any, task: Any) -> None:
        if overlapping:
            entered[task.id].set()
            await released[task.id].wait()
        await fire_mod._send_prompt(deps, conv, object(), task)

    on_fire = build_on_fire(deps, launch_dispatch=_launch)
    await on_fire(0, "task_1")
    if overlapping:
        await asyncio.wait_for(entered["task_1"].wait(), 10)
        [first_fire] = fire_mod._PENDING_FIRES
        await on_fire(0, "task_2")
        await asyncio.wait_for(entered["task_2"].wait(), 10)
        [second_fire] = fire_mod._PENDING_FIRES - {first_fire}
        attempts = [("task_1", first_fire), ("task_2", second_fire)]
        if failure == "two_before_send_last_fails_first":
            attempts.reverse()
        for task_id, attempt in attempts:
            released[task_id].set()
            await asyncio.wait_for(asyncio.shield(attempt), 10)
    if failure == "cancelled_while_stamping":
        assert await asyncio.to_thread(stamp_entered.wait, 10)
        for fire in fire_mod._PENDING_FIRES:
            fire.cancel()
        await asyncio.sleep(0)
        stamp_released.set()
    await _drain()

    run_b = store.runs[0]["run_id"] if store.runs else None
    if failure.startswith("cancelled"):
        assert store.runs == []
    else:
        assert [(run["status"], run["error_code"]) for run in store.runs] == [
            ("failed", "launch_failed")
        ] * (2 if overlapping else 1)
    assert sent == ([session_id] if failure == "while_sending" else [])
    if failure in {"settlement_failure", "abandoned_pending"}:
        from omnigent.server.scheduled.run_reconciler import STALE_RUN_MAX_AGE_SECONDS
        from omnigent.stores.conversation_store import SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX

        assert run_b is not None
        fresh = SqlAlchemyConversationStore(db_uri)
        assert fresh.get_conversation(session_id).labels[SCHEDULED_TASK_RUN_LABEL_KEY] == run_b
        assert not fresh.clear_scheduled_run_label(session_id, run_a, pending_run_finished=True)
        assert not fresh.clear_scheduled_run_label(session_id, run_b)
        if failure == "abandoned_pending":
            later = int(time.time()) + STALE_RUN_MAX_AGE_SECONDS + 1
            monkeypatch.setattr(
                "omnigent.stores.conversation_store.sqlalchemy_store.now_epoch", lambda: later
            )
        assert fresh.clear_scheduled_run_label(
            session_id, run_b, pending_run_finished=failure == "settlement_failure"
        )
        fresh.update_scheduled_run_label(session_id, run_b, action="rollback")
        labels = fresh.get_conversation(session_id).labels
        assert SCHEDULED_TASK_RUN_LABEL_KEY not in labels
        assert SCHEDULED_TASK_PENDING_RUN_LABEL_PREFIX + run_b not in labels
    else:
        label = real.get_conversation(session_id).labels[SCHEDULED_TASK_RUN_LABEL_KEY]
        assert label == {
            "while_sending": run_b,
            "after_a_later_stamp": run_c,
            "after_an_earlier_stamp": run_c,
        }.get(failure, run_a)


@pytest.mark.asyncio
@pytest.mark.parametrize("live_status", ["running", "waiting"])
async def test_continue_sends_while_an_earlier_turn_is_still_going(live_status: str) -> None:
    """The prompt joins the busy session; the earlier run is left to its own turn end."""
    conv_store = _ExistingConversationStore(
        _continued_session(live_status=live_status, runner_last_seen=int(time.time()))
    )
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task()})
    store.running_runs["conv_prev"] = _running_run(fired_at=int(time.time()))

    launched = await _fire_once(_deps(store, conversation_store=conv_store))

    assert [conv.id for conv in launched] == ["conv_prev"]
    assert [(run["status"], run["conversation_id"]) for run in store.runs] == [
        ("succeeded", "conv_prev")
    ]
    assert store.run_updates == []


@pytest.mark.asyncio
async def test_continue_budget_is_per_fire_on_top_of_session_spend() -> None:
    """The baseline is the spend the budget policy enforces, sub-agents included.

    The earlier run's cap is updated by the session's fixed id, without reading
    the session's policies.
    """
    conv_store = _ExistingConversationStore(
        _continued_session(session_usage={"total_cost_usd": 1.0}),
        _FakeConversation(
            id="conv_child",
            agent_id="ag_1",
            parent_conversation_id="conv_prev",
            root_conversation_id="conv_prev",
            session_usage={"total_cost_usd": 2.25},
        ),
    )
    policy_store = FakePolicyStore()
    policy_store.create(
        policy_id=fire_mod._cost_budget_policy_id("task_1", "conv_prev"),
        session_id="conv_prev",
        name=fire_mod._COST_BUDGET_POLICY_NAME,
        type="python",
        handler=fire_mod._COST_BUDGET_HANDLER,
        factory_params={"max_cost_usd": 2.0},
    )
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task(max_cost_usd=2.0)})

    await _fire_once(_deps(store, conversation_store=conv_store, policy_store=policy_store))

    # Updated in place, so a failed write would leave the earlier cap in force.
    assert policy_store.session_reads == 0
    assert policy_store.deleted == []
    [cap] = policy_store.created
    assert cap["policy_id"] == fire_mod._cost_budget_policy_id("task_1", "conv_prev")
    assert cap["factory_params"] == {"max_cost_usd": 5.25}


def _seeded_budget(policy_store: Any, policy_id: str) -> None:
    policy_store.create(
        policy_id=policy_id,
        session_id="conv_prev",
        name=fire_mod._COST_BUDGET_POLICY_NAME,
        type="python",
        handler=fire_mod._COST_BUDGET_HANDLER,
        factory_params={"max_cost_usd": 2.0},
    )


@pytest.mark.asyncio
async def test_continue_fails_on_a_cost_cap_it_did_not_set() -> None:
    """A cap under another id, such as one from before caps had a fixed id, would keep
    applying; the run fails before the prompt is sent, and the cap is left alone."""
    conv_store = _ExistingConversationStore(_continued_session())
    policy_store = FakePolicyStore()
    _seeded_budget(policy_store, "pol_earlier")
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task(max_cost_usd=2.0)})

    launched = await _fire_once(
        _deps(store, conversation_store=conv_store, policy_store=policy_store)
    )

    assert launched == []
    assert [(run["status"], run["error_code"]) for run in store.runs] == [
        ("failed", "continued_session_budget_conflict")
    ]
    assert "pol_earlier" not in policy_store.deleted
    assert policy_store.session_reads == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("budget", [2.0, None])
async def test_continue_never_changes_another_automations_cost_cap(budget: float | None) -> None:
    """Automation X capped session S; automation Y continues S too. Y never replaces or
    removes X's cap. A budgeted Y fails before the prompt is sent; an unbudgeted Y
    runs under X's cap, which stays in force."""
    conv_store = _ExistingConversationStore(_continued_session())
    policy_store = FakePolicyStore()
    x_cap = fire_mod._cost_budget_policy_id("task_x", "conv_prev")
    _seeded_budget(policy_store, x_cap)
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task(max_cost_usd=budget)})

    launched = await _fire_once(
        _deps(store, conversation_store=conv_store, policy_store=policy_store)
    )

    assert x_cap not in policy_store.deleted
    assert [(p["policy_id"], p["factory_params"]) for p in policy_store.created] == [
        (x_cap, {"max_cost_usd": 2.0})
    ]
    if budget is None:
        assert [conv.id for conv in launched] == ["conv_prev"]
    else:
        assert launched == []
        assert [(run["status"], run["error_code"]) for run in store.runs] == [
            ("failed", "continued_session_budget_conflict")
        ]


class _RacingPolicyStore(FakePolicyStore):
    """Another run creates the fixed-id cap between this run's update and its create."""

    def update(self, policy_id: str, session_id: str, **_: Any) -> Any:
        return None


class _FailingUpdatePolicyStore(FakePolicyStore):
    def update(self, policy_id: str, session_id: str, **_: Any) -> Any:
        raise RuntimeError("policy store unavailable")


@pytest.mark.asyncio
async def test_continue_fails_when_its_cost_cap_cannot_be_set() -> None:
    """The earlier cap stays in force and no prompt runs without the configured budget."""
    conv_store = _ExistingConversationStore(_continued_session())
    policy_store = _FailingUpdatePolicyStore()
    _seeded_budget(policy_store, fire_mod._cost_budget_policy_id("task_1", "conv_prev"))
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task(max_cost_usd=2.0)})

    launched = await _fire_once(
        _deps(store, conversation_store=conv_store, policy_store=policy_store)
    )

    assert launched == []
    assert [(run["status"], run["error_code"]) for run in store.runs] == [
        ("failed", "continued_session_budget_failed")
    ]
    assert policy_store.deleted == []
    assert policy_store.created[0]["factory_params"] == {"max_cost_usd": 2.0}


@pytest.mark.asyncio
async def test_continue_without_a_policy_store_fails_the_capped_fire_closed() -> None:
    conv_store = _ExistingConversationStore(_continued_session())
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task(max_cost_usd=2.0)})

    launched = await _fire_once(_deps(store, conversation_store=conv_store, policy_store=None))

    assert launched == []
    [run] = store.runs
    assert (run["status"], run["error_code"]) == ("failed", "continued_session_budget_failed")
    assert run["conversation_id"] == "conv_prev"
    assert conv_store.created == []
    assert conv_store.deleted == []


@pytest.mark.asyncio
async def test_continue_runs_when_another_run_just_set_the_cap() -> None:
    conv_store = _ExistingConversationStore(_continued_session())
    policy_store = _RacingPolicyStore()
    _seeded_budget(policy_store, fire_mod._cost_budget_policy_id("task_1", "conv_prev"))
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task(max_cost_usd=2.0)})

    launched = await _fire_once(
        _deps(store, conversation_store=conv_store, policy_store=policy_store)
    )

    assert [conv.id for conv in launched] == ["conv_prev"]
    assert [run["status"] for run in store.runs] == ["succeeded"]


@pytest.mark.asyncio
async def test_continue_with_budget_cleared_drops_the_earlier_cap() -> None:
    conv_store = _ExistingConversationStore(_continued_session())
    policy_store = FakePolicyStore()
    policy_store.create(
        policy_id=fire_mod._cost_budget_policy_id("task_1", "conv_prev"),
        session_id="conv_prev",
        name=fire_mod._COST_BUDGET_POLICY_NAME,
        type="python",
        handler=fire_mod._COST_BUDGET_HANDLER,
        factory_params={"max_cost_usd": 2.0},
    )
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task(max_cost_usd=None)})

    await _fire_once(_deps(store, conversation_store=conv_store, policy_store=policy_store))

    assert policy_store.deleted == [fire_mod._cost_budget_policy_id("task_1", "conv_prev")]
    assert len(policy_store.created) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("launch_begins", ["before", "after"])
async def test_a_continue_waits_for_the_first_sandbox_still_provisioning(
    monkeypatch: pytest.MonkeyPatch, launch_begins: str
) -> None:
    """The prompt is sent once the first run's sandbox binds, as a user's message would be.

    The first run records its session a moment before it begins the launch, so a
    run may also arrive before the launch is tracked.
    """
    from omnigent.server.managed_hosts import ManagedLaunchTracker
    from omnigent.server.routes import sessions

    task = _sandbox_continue_task(session_id="conv_prev")
    own = continued_sandbox_host_id(task.id, task.workspace_id)
    monkeypatch.setattr(fire_mod, "_LAUNCH_START_POLL_S", 0.01)
    tracker = ManagedLaunchTracker()
    if launch_begins == "before":
        tracker.begin("conv_prev")
    conv_store = _ExistingConversationStore(_continued_session(host_id=None, workspace=None))
    reached: list[str | None] = []
    unattended_flags: list[bool] = []

    async def _connected(*, conv: Any, unattended: bool = False, **_: Any) -> tuple[object, Any]:
        # Stands in for the runner wake path, which this test does not exercise.
        reached.append(conv.host_id)
        unattended_flags.append(unattended)
        return object(), conv

    monkeypatch.setattr(sessions, "ensure_runner_connected", _connected)
    monkeypatch.setattr(fire_mod, "_send_prompt", AsyncMock())
    store = FakeScheduledTaskStore(rows={"task_1": task})
    hosts = FakeHostStore()
    dispatch = fire_mod._make_reuse_dispatch(
        _deps(store, conversation_store=conv_store, managed_launches=tracker, host_store=hosts)
    )

    sending = asyncio.create_task(dispatch(conv_store.existing["conv_prev"], task))
    await asyncio.sleep(0.05)
    if launch_begins == "after":
        tracker.begin("conv_prev")
        await asyncio.sleep(0.05)
    assert not sending.done() and reached == []
    conv_store.existing["conv_prev"] = _continued_session(host_id=own, workspace="/ws")
    hosts.hosts[own] = _FakeHost(own, RESERVED_USER_LOCAL, sandbox_provider="agent_sandbox")
    tracker.finish("conv_prev")
    await sending

    assert reached == [own]
    # No user waits on an automation's wake, so a failing sandbox backs off.
    assert unattended_flags == [True]
    fire_mod._send_prompt.assert_awaited_once()


@pytest.mark.asyncio
async def test_a_sandbox_continue_never_reaches_a_runner_outside_its_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With no sandbox launch in flight, a hostless session's runner is a local one."""
    from omnigent.server.managed_hosts import ManagedLaunchTracker
    from omnigent.server.routes import sessions

    connect = AsyncMock()
    monkeypatch.setattr(sessions, "ensure_runner_connected", connect)
    monkeypatch.setattr(fire_mod, "_LAUNCH_START_WAIT_S", 0.05)
    monkeypatch.setattr(fire_mod, "_LAUNCH_START_POLL_S", 0.01)
    task = _sandbox_continue_task(session_id="conv_prev")
    conv_store = _ExistingConversationStore(_continued_session(host_id=None, workspace=None))
    dispatch = fire_mod._make_reuse_dispatch(
        _deps(
            FakeScheduledTaskStore(rows={"task_1": task}),
            conversation_store=conv_store,
            managed_launches=ManagedLaunchTracker(),
        )
    )

    with pytest.raises(RuntimeError, match="not bound to the automation's sandbox"):
        await dispatch(conv_store.existing["conv_prev"], task)
    connect.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure", ["unreachable", "runner-unavailable", "unexpected", "ownership"]
)
async def test_continue_dispatch_failure_records_a_failed_run(
    failure: str, caplog: pytest.LogCaptureFixture
) -> None:
    from omnigent.errors import ErrorCode, OmnigentError

    conv_store = _ExistingConversationStore(_continued_session())
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task()})

    error = {
        "unreachable": fire_mod._SessionUnreachableError("no runner can be reached or woken"),
        "runner-unavailable": OmnigentError(
            "runner unavailable", code=ErrorCode.RUNNER_UNAVAILABLE
        ),
        "unexpected": RuntimeError("runner never came up"),
        "ownership": fire_mod._CannotLaunchScheduledFire(
            "host not owned", error_code="host_not_owned"
        ),
    }[failure]

    async def _launch(conv: Any, task: Any) -> None:
        raise error

    with caplog.at_level(logging.WARNING, logger=fire_mod._logger.name):
        await build_on_fire(_deps(store, conversation_store=conv_store), launch_dispatch=_launch)(
            0, "task_1"
        )
        await _drain()

    assert [(run["status"], run["error_code"], run["conversation_id"]) for run in store.runs] == [
        ("failed", "host_not_owned" if failure == "ownership" else "launch_failed", "conv_prev")
    ]
    records = [record for record in caplog.records if record.name == fire_mod._logger.name]
    logged_exception = failure in ("unexpected", "ownership")
    expected_level = logging.ERROR if logged_exception else logging.WARNING
    assert [record.levelno for record in records] == [expected_level]
    assert (records[0].exc_info is not None) == logged_exception


class _UnreadableHostStore(FakeHostStore):
    """A host store whose row reads fail, as an unavailable database does."""

    def get_host(self, host_id: str) -> None:
        raise RuntimeError("database unavailable")


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["local_connection", "lookup_fails"])
async def test_offline_check_is_false_for_a_host_connected_here_or_not_readable(
    case: str, caplog: pytest.LogCaptureFixture
) -> None:
    """A host connected here is not offline; a failed host-row read counts as not offline."""
    connected = case == "local_connection"
    hosts = (
        FakeHostStore({"host_1": _FakeHost("host_1", RESERVED_USER_LOCAL)})
        if connected
        else _UnreadableHostStore()
    )
    registry = FakeHostRegistry(online={"host_1"} if connected else set())
    deps = _deps(FakeScheduledTaskStore(rows={}), host_store=hosts, host_registry=registry)
    with caplog.at_level(logging.WARNING, logger=fire_mod._logger.name):
        assert await fire_mod._is_offline_user_host(deps, "host_1") is False
    warnings = [r for r in caplog.records if r.name == fire_mod._logger.name]
    assert [(r.levelno, r.exc_info is not None) for r in warnings] == (
        [] if connected else [(logging.WARNING, True)]
    )


@pytest.mark.asyncio
async def test_offline_host_check_keeps_the_loop_running_while_the_registry_is_busy() -> None:
    """The offline check waits for a busy host registry off the event loop."""
    from omnigent.server.host_registry import HostRegistry

    registry = HostRegistry()
    hosts = FakeHostStore({"host_1": _FakeHost("host_1", RESERVED_USER_LOCAL)})
    deps = _deps(FakeScheduledTaskStore(rows={}), host_store=hosts, host_registry=registry)
    held, release = threading.Event(), threading.Event()

    def _hold_registry_lock() -> None:
        with registry._lock:
            held.set()
            release.wait(timeout=2)

    holder = threading.Thread(target=_hold_registry_lock)
    holder.start()
    try:
        assert held.wait(timeout=2)
        check = asyncio.create_task(fire_mod._is_offline_user_host(deps, "host_1"))
        await asyncio.sleep(0.05)
        assert not check.done()
    finally:
        release.set()
        holder.join(timeout=2)
    assert await check is True


# Whether a runner that never connected makes its startup ``rate_limited``, by the
# deployment's features, the scheduler, and what its host reports about the runner.
_NEVER_CONNECTED_CASES = pytest.mark.parametrize(
    ("features", "dispatch", "status", "error_code", "asked"),
    [
        ("serving_capacity", True, "alive", "rate_limited", 1),
        ("serving_capacity", True, "dead", "launch_failed", 1),
        ("serving_capacity", True, None, "launch_failed", 1),
        ("", True, "alive", "launch_failed", 0),
        ("serving_capacity,-automation_deferred_starts", True, "alive", "launch_failed", 0),
        ("serving_capacity", False, "alive", "launch_failed", 0),
    ],
    ids=["alive", "dead", "status_unknown", "flag_off", "flag_named_off", "legacy_timers"],
)


def _runner_statuses(
    monkeypatch: pytest.MonkeyPatch, status: str | None
) -> tuple[list[str], list[str]]:
    """Answer host runner-status queries with *status*, and accept stops.

    Returns the runners asked about and the runners stopped.
    """
    import omnigent.server.routes.sessions as sessions_routes

    asked: list[str] = []
    stopped: list[str] = []

    async def _query(host_conn: Any, host_registry: Any, runner_id: str) -> str | None:
        asked.append(runner_id)
        return status

    async def _stop(session_id: str, host_id: str, runner_id: str, *_: Any, **__: Any) -> bool:
        stopped.append(runner_id)
        return True

    monkeypatch.setattr(sessions_routes, "_query_host_runner_status", _query)
    monkeypatch.setattr(sessions_routes, "_stop_session_host_runner", _stop)
    return asked, stopped


def _scheduler_state(features: str, dispatch: bool) -> SimpleNamespace:
    """An ``app.state`` with *features*, on the database scheduler or legacy timers."""
    return SimpleNamespace(
        feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}),
        scheduled_task_dispatch_enabled=dispatch,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("retries", [True, False], ids=["timer_host_retries", "off"])
@pytest.mark.parametrize("host_row", ["on_another_replica", "gone", "absent"])
async def test_a_timer_whose_host_is_on_another_replica_is_refused_unsent(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, host_row: str, retries: bool
) -> None:
    """A timer whose self-hosted host is connected to another replica is refused before any
    wake, certified to precede any write; with the host nowhere, it stays unreachable.

    Through the real router and wake ladder, a try reads the host row no more often than
    with the feature off, also when the session names a host with no row (an imported
    session) on a managed deployment.
    """
    from omnigent.errors import WrongReplicaError
    from omnigent.runner.routing import RunnerRouter
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.managed_hosts import ManagedSandboxConfig, ManagedSandboxDeployment
    from omnigent.stores.host_store import HostStore
    from tests.server.helpers import FakeSandboxLauncher

    host_id = "3f6c1d8e2a4b4c9d8e7f6a5b4c3d2e1f"
    hosts = HostStore(db_uri)
    host_elsewhere = host_row == "on_another_replica"
    # Its tunnel is on another replica, or gone: this replica holds neither host nor runner.
    if host_row != "absent":
        hosts.upsert_on_connect(host_id=host_id, name="laptop", user_id=RESERVED_USER_LOCAL)
    if host_row == "gone":
        hosts.set_offline(host_id)
    sandbox_config = (
        ManagedSandboxDeployment.single(
            ManagedSandboxConfig(
                server_url="https://managed-test.example.com",
                launcher_factory=lambda: FakeSandboxLauncher(can_resume=True),
                token_ttl_s=3600,
                provider="islo",
            )
        )
        if host_row == "absent"
        else None
    )
    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation(
        agent_id=None, host_id=host_id, runner_id="runner_elsewhere", workspace="/home/me/repo"
    )
    host_registry = HostRegistry()
    tunnels = TunnelRegistry()
    app_state = SimpleNamespace(
        feature_flags=resolve_feature_flags(
            {"OMNIGENT_FEATURES": "" if retries else "-timer_host_retries"}
        ),
        host_store=hosts,
        host_registry=host_registry,
        tunnel_registry=tunnels,
        sandbox_config=sandbox_config,
        managed_launches=None,
    )
    router = RunnerRouter(
        registry=tunnels,
        conversation_store=conversations,
        host_registry=host_registry,
        host_store=hosts,
    )
    send = AsyncMock()
    monkeypatch.setattr(fire_mod, "_send_prompt", send)
    task = _task(
        kind="timer", prompt="[System: timer task_1 fired]", rrule="FREQ=SECONDLY;INTERVAL=300"
    )
    dispatch = fire_mod._make_reuse_dispatch(
        _deps(
            FakeScheduledTaskStore(rows={"task_1": task}),
            conversation_store=conversations,
            host_store=hosts,
            host_registry=host_registry,
            tunnel_registry=tunnels,
            runner_router=router,
            sandbox_config=sandbox_config,
            app_state=app_state,
        )
    )

    refusal = (
        WrongReplicaError if retries and host_elsewhere else fire_mod._SessionUnreachableError
    )
    with recorded_statements(db_uri) as statements, pytest.raises(refusal) as refused:
        await dispatch(conv, task)
    if isinstance(refused.value, WrongReplicaError):
        assert refused.value.host_id == host_id
        assert refused.value.replay_safe
    send.assert_not_awaited()
    # Besides the session reads every firing makes, the early check reads the host row
    # once and the wake ladder reuses what it read. With no row, the router's absence
    # check reads it as well, with the feature on or off.
    host_reads = [sql for sql in statements if "FROM hosts" in " ".join(sql.split())]
    assert len(host_reads) == (2 if host_row == "absent" else 1), host_reads


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox", ["connected", "stopped", "in_flight", "unsharded"])
@pytest.mark.parametrize("retries", [True, False], ids=["timer_host_retries", "off"])
async def test_a_timer_never_wakes_a_managed_host_connected_to_another_replica(
    db_uri: str, monkeypatch: pytest.MonkeyPatch, retries: bool, sandbox: str
) -> None:
    """A timer whose resumable managed host is connected elsewhere is refused before any wake.

    Waking it here would restart a healthy host, and each retry would restart it again.
    A stopped sandbox or a wake already in flight goes on as before, without the early
    check reading the host or asking the provider a second time. So does a live row on a
    deployment that doesn't shard host traffic, where no other replica can hold the host:
    its daemon is gone, and only the wake brings it back.
    """
    from omnigent.errors import WrongReplicaError
    from omnigent.runner.routing import RunnerRouter
    from omnigent.runner.transports.ws_tunnel.registry import TunnelRegistry
    from omnigent.server.host_registry import HostRegistry
    from omnigent.server.managed_hosts import (
        ManagedLaunchTracker,
        ManagedSandboxConfig,
        ManagedSandboxDeployment,
    )
    from omnigent.server.routes import _host_launch, sessions
    from omnigent.stores.host_store import HostStore
    from tests.server.helpers import FakeSandboxLauncher

    monkeypatch.setattr(_host_launch, "_deployment_is_sharded", lambda: sandbox != "unsharded")
    host_id = "7c1e9a24b5d84f3e8a6b0c2d4e6f8a10"
    hosts = HostStore(db_uri)
    hosts.register_managed_host(
        host_id=host_id,
        name="managed-elsewhere",
        user_id=RESERVED_USER_LOCAL,
        token="tok-managed-elsewhere",
        provider="islo",
        sandbox_id="sb-managed-elsewhere",
        token_expires_at=2**31 - 1,
    )
    # Its tunnel is on another replica: the shared row is live, this replica holds nothing.
    hosts.upsert_on_connect(host_id=host_id, name="managed-elsewhere", user_id=RESERVED_USER_LOCAL)
    conversations = SqlAlchemyConversationStore(db_uri)
    conv = conversations.create_conversation(
        agent_id=None, host_id=host_id, workspace="/root/workspace"
    )
    launcher = FakeSandboxLauncher(can_resume=True)
    launcher.provider = "islo"  # type: ignore[misc]
    status_calls: list[str] = []

    def _is_running(sandbox_id: str) -> bool:
        status_calls.append(sandbox_id)
        return sandbox != "stopped"

    launcher.is_running = _is_running  # type: ignore[method-assign]
    sandbox_config = ManagedSandboxDeployment.single(
        ManagedSandboxConfig(
            server_url="https://managed-test.example.com",
            launcher_factory=lambda: launcher,
            token_ttl_s=3600,
            provider="islo",
        )
    )
    tracker = ManagedLaunchTracker()
    wakes: list[str] = []

    def _wake(**_: Any) -> None:
        # Where the provider resume and host restart would start; settles at once.
        wakes.append(host_id)
        tracker.begin(conv.id)
        tracker.finish(conv.id)

    monkeypatch.setattr(sessions, "_kick_managed_wake", _wake)
    host_registry = HostRegistry()
    tunnels = TunnelRegistry()
    app_state = SimpleNamespace(
        feature_flags=resolve_feature_flags(
            {"OMNIGENT_FEATURES": "" if retries else "-timer_host_retries"}
        ),
        host_store=hosts,
        host_registry=host_registry,
        tunnel_registry=tunnels,
        sandbox_config=sandbox_config,
        managed_launches=tracker,
    )
    router = RunnerRouter(
        registry=tunnels,
        conversation_store=conversations,
        host_registry=host_registry,
        host_store=hosts,
    )
    send = AsyncMock()
    monkeypatch.setattr(fire_mod, "_send_prompt", send)
    task = _task(
        kind="timer", prompt="[System: timer task_1 fired]", rrule="FREQ=SECONDLY;INTERVAL=300"
    )
    dispatch = fire_mod._make_reuse_dispatch(
        _deps(
            FakeScheduledTaskStore(rows={"task_1": task}),
            conversation_store=conversations,
            host_store=hosts,
            host_registry=host_registry,
            tunnel_registry=tunnels,
            runner_router=router,
            sandbox_config=sandbox_config,
            managed_launches=tracker,
            app_state=app_state,
        )
    )

    # Two successive tries, as a retried firing makes.
    for _ in range(2):
        status_calls.clear()
        if sandbox == "in_flight":
            tracker.begin(conv.id)
            asyncio.get_running_loop().call_later(0.05, tracker.finish, conv.id)
        before = len(wakes)
        with (
            recorded_statements(db_uri) as statements,
            pytest.raises(WrongReplicaError) as refused,
        ):
            await asyncio.wait_for(dispatch(conv, task), 10)
        assert refused.value.host_id == host_id
        # A connected host is refused on the one host read and provider call
        # the early check makes. Otherwise the wake goes ahead on those same
        # observations, so a try costs what it costs with the feature off.
        queries = [sql for sql in statements if not sql.startswith("PRAGMA")]
        assert len(queries) == (1 if retries and sandbox == "connected" else 3), queries
        assert all(sql.startswith("SELECT hosts.") for sql in queries), queries
        assert status_calls == ["sb-managed-elsewhere"]
        # Off, a connected host is woken as before; a stopped sandbox or an unsharded
        # deployment's live row is woken either way, and an in-flight wake is joined
        # rather than repeated.
        woke = {
            "connected": not retries,
            "stopped": True,
            "in_flight": False,
            "unsharded": True,
        }[sandbox]
        assert wakes[before:] == ([host_id] if woke else [])
    send.assert_not_awaited()


@pytest.mark.asyncio
@_NEVER_CONNECTED_CASES
async def test_a_new_sessions_runner_that_never_connected_is_rate_limited_while_alive(
    monkeypatch: pytest.MonkeyPatch,
    features: str,
    dispatch: bool,
    status: str | None,
    error_code: str,
    asked: int,
) -> None:
    import omnigent.server.routes._host_launch as host_launch
    import omnigent.server.routes.sessions as sessions_routes

    def _resolve_host_launch(**kwargs: Any) -> Any:
        conv = kwargs["conversation_store"].get_conversation("conv_1")
        return SimpleNamespace(conv=conv, conn=object())

    async def _launch_runner_on_host(*args: Any) -> Any:
        return SimpleNamespace(error=None, runner_id="runner_1")

    async def _never_connects(*args: Any, **kwargs: Any) -> None:
        return None

    monkeypatch.setattr(host_launch, "resolve_host_launch", _resolve_host_launch)
    monkeypatch.setattr(sessions_routes, "_launch_runner_on_host", _launch_runner_on_host)
    monkeypatch.setattr(sessions_routes, "_wait_for_runner_client", _never_connects)
    queried, stopped = _runner_statuses(monkeypatch, status)
    dispatcher = fire_mod._make_connected_host_dispatch(
        _deps(
            FakeScheduledTaskStore(rows={"task_1": _task()}),
            conversation_store=FakeConversationStore(),
            host_store=FakeHostStore({"host_1": _FakeHost("host_1", RESERVED_USER_LOCAL)}),
            host_registry=FakeHostRegistry(online={"host_1"}),
            agent_store=FakeAgentStore({"ag_1": _FakeAgent("ag_1", bundle_location="ag_1/rev1")}),
            app_state=_scheduler_state(features, dispatch),
        )
    )

    with pytest.raises(RuntimeError) as failure:
        await dispatcher(_FakeConversation(id="conv_1", agent_id="ag_1"), _task(user_id=None))

    assert fire_mod._launch_failure(failure.value)["error_code"] == error_code
    # Off, nothing asks the host; on, one status query on this failure path.
    assert queried == ["runner_1"] * asked
    # A deferred try launches its own runner, so this run's unused one is stopped.
    assert stopped == (["runner_1"] if error_code == "rate_limited" else [])


@pytest.mark.asyncio
@_NEVER_CONNECTED_CASES
async def test_a_continued_sessions_runner_that_never_connected_is_rate_limited_while_alive(
    monkeypatch: pytest.MonkeyPatch,
    features: str,
    dispatch: bool,
    status: str | None,
    error_code: str,
    asked: int,
) -> None:
    from omnigent.server.routes import sessions

    async def _unreachable(*, conv: Any, **_: Any) -> tuple[None, Any]:
        return None, conv

    monkeypatch.setattr(sessions, "ensure_runner_connected", _unreachable)
    queried, stopped = _runner_statuses(monkeypatch, status)
    conv_store = _ExistingConversationStore(_continued_session(runner_id="runner_prev"))
    dispatcher = fire_mod._make_reuse_dispatch(
        _deps(
            FakeScheduledTaskStore(rows={"task_1": _continuing_task()}),
            conversation_store=conv_store,
            host_registry=FakeHostRegistry(online={"host_1"}),
            app_state=_scheduler_state(features, dispatch),
        )
    )

    with pytest.raises(RuntimeError) as failure:
        await dispatcher(conv_store.existing["conv_prev"], _continuing_task())

    assert fire_mod._launch_failure(failure.value)["error_code"] == error_code
    assert queried == ["runner_prev"] * asked
    # The continued session's runner is the session's own; a deferred try wakes it again.
    assert stopped == []


@pytest.mark.asyncio
async def test_the_deferred_starts_gate_is_read_off_the_event_loop() -> None:
    """A deployment's gate may block on a remote flag service, so it's read in a thread."""
    readers: list[int] = []

    class _RecordingFlags:
        def enabled(self, feature: Any) -> bool:
            readers.append(threading.get_ident())
            return False

    state = SimpleNamespace(feature_flags=_RecordingFlags(), scheduled_task_dispatch_enabled=True)
    deps = _deps(FakeScheduledTaskStore(rows={}), app_state=state)

    await fire_mod._raise_if_runner_alive(deps, object(), "runner_1")

    assert readers
    assert threading.get_ident() not in readers


@pytest.mark.parametrize(
    ("enabled", "source_length"), [(False, 5), (True, 5), (True, 256), (True, 257)]
)
async def test_random_worktree_is_created_per_new_session(
    monkeypatch: pytest.MonkeyPatch, db_uri: str, enabled: bool, source_length: int
) -> None:
    from omnigent.server.routes import _host_worktree
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    source = "/" + "r" * (source_length - 1)
    task = _task(
        base_branch="HEAD" if enabled else None,
        workspace=source,
        agent_id=generate_agent_id(),
        host_id="a" * 32,
    )
    deps = _deps(FakeScheduledTaskStore(), host_registry=FakeHostRegistry({"a" * 32}))
    create = AsyncMock(
        side_effect=[
            _host_worktree.CreatedWorktree(
                f"/repo-worktrees/run-{i}", f"run-{i}", f"/repo-worktrees/run-{i}/src"
            )
            for i in range(2)
        ]
    )
    monkeypatch.setattr(_host_worktree, "create_worktree_on_host", create)
    for i in range(2):
        conv = await fire_mod._create_session(
            deps, task, labels=fire_mod._session_labels(task), workflow=None
        )
        saved = deps.conversation_store.created[-1]
        assert saved["workspace"] == (f"/repo-worktrees/run-{i}/src" if enabled else source)
        assert saved["git_branch"] == (f"run-{i}" if enabled else None)
        if enabled:
            assert saved["labels"][
                _host_worktree.WORKTREE_ROOT_LABEL_KEY
            ] == _host_worktree.worktree_root_fingerprint(f"/repo-worktrees/run-{i}")
            # The next firing accepts the relocated directory and bypasses creation.
            persisted = SqlAlchemyConversationStore(db_uri)
            stored = persisted.create_conversation(**saved)
            conv = persisted.get_conversation(stored.id)
            assert conv is not None
            assert conv.labels[
                fire_mod.SCHEDULED_TASK_WORKTREE_SOURCE_LABEL_KEY
            ] == worktree_root_fingerprint(source)
            continuing = replace(task, session_mode="continue", session_id=conv.id)
            assert (
                await fire_mod.continued_session_problem(
                    continuing, conv, host_store=None, permission_store=None
                )
                is None
            )
    assert create.await_count == (2 if enabled else 0)
    if enabled:
        calls = [call.kwargs for call in create.await_args_list]
        assert calls[0]["branch_name"] != calls[1]["branch_name"]
        assert all(call["repo_path"] == source and call["base_branch"] == "HEAD" for call in calls)
    assert task.workspace == source


@pytest.mark.parametrize("failure", ["create", "update", "labels", "reasoning", "presentation"])
async def test_random_worktree_rolls_back_when_session_creation_fails(
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    from omnigent.server.routes import _host_worktree
    from omnigent.server.routes._sessions import helpers

    deps = _deps(
        FakeScheduledTaskStore(),
        host_registry=FakeHostRegistry({"host_1"}),
        conversation_store=FakeConversationStore(fail_create=failure == "create"),
    )
    if failure in ("update", "labels"):
        method = "update_conversation" if failure == "update" else "set_labels"
        monkeypatch.setattr(
            deps.conversation_store, method, Mock(side_effect=RuntimeError("create failed"))
        )
    if failure in ("reasoning", "presentation"):
        method = "_spec_reasoning_effort" if failure == "reasoning" else "_presentation_labels"
        monkeypatch.setattr(fire_mod, method, AsyncMock(side_effect=RuntimeError("create failed")))
    elif failure == "labels":
        monkeypatch.setattr(
            fire_mod, "_presentation_labels", AsyncMock(return_value={"presentation": "terminal"})
        )
    monkeypatch.setattr(
        _host_worktree,
        "create_worktree_on_host",
        AsyncMock(return_value=_host_worktree.CreatedWorktree("/repo-worktrees/new", "new")),
    )
    remove = AsyncMock()
    monkeypatch.setattr(helpers, "_remove_session_worktree_best_effort", remove)
    with pytest.raises(RuntimeError, match="create failed"):
        await fire_mod._create_session(
            deps,
            _task(base_branch="HEAD", model_override="custom" if failure == "update" else None),
            labels=fire_mod._session_labels(_task()),
            workflow=None,
        )
    assert deps.conversation_store.deleted == ([] if failure == "create" else ["conv_1"])
    assert remove.await_count == 1
    assert remove.call_args.kwargs["worktree_path"] == "/repo-worktrees/new"
    assert remove.call_args.kwargs["delete_branch"] is True


async def test_unused_session_discards_its_random_worktree(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes._host_worktree import (
        WORKTREE_ROOT_LABEL_KEY,
        worktree_root_fingerprint,
    )
    from omnigent.server.routes._sessions import helpers

    conv = _continued_session(
        workspace="/repo-worktrees/unused/src",
        git_branch="unused",
        labels={WORKTREE_ROOT_LABEL_KEY: worktree_root_fingerprint("/repo-worktrees/unused")},
    )
    deps = _deps(FakeScheduledTaskStore())
    remove = AsyncMock()
    monkeypatch.setattr(helpers, "_remove_session_worktree_best_effort", remove)
    await fire_mod._discard_session(deps, conv)
    assert remove.await_count == 1
    assert remove.call_args.kwargs["worktree_path"] == "/repo-worktrees/unused"
    assert remove.call_args.kwargs["branch"] == "unused"
    assert deps.conversation_store.deleted == [conv.id]


@pytest.mark.parametrize("unavailable", [False, True])
async def test_random_worktree_failure_preserves_host_error(
    monkeypatch: pytest.MonkeyPatch, unavailable: bool
) -> None:
    from omnigent.server.routes import _host_worktree

    error_type = (
        _host_worktree.WorktreeHostUnavailableError
        if unavailable
        else _host_worktree.WorktreeProxyError
    )
    monkeypatch.setattr(
        _host_worktree,
        "create_worktree_on_host",
        AsyncMock(side_effect=error_type("repository unavailable")),
    )
    store = FakeScheduledTaskStore(rows={"task_1": _task(base_branch="HEAD")})
    deps = _deps(store, host_registry=FakeHostRegistry({"host_1"}))
    assert await _fire_once(deps) == []
    assert deps.conversation_store.created == []
    assert store.runs[0]["error"] == "repository unavailable"
    assert store.runs[0]["error_code"] == (
        "host_offline" if unavailable else "worktree_create_failed"
    )


@pytest.mark.parametrize("stage", ["worktree", "project", "insert", "presentation"])
async def test_cancelled_session_creation_waits_for_writes_before_cleanup(
    monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    import threading

    from omnigent.server.routes import _host_worktree
    from omnigent.server.routes._sessions import helpers

    entered = asyncio.Event()
    release = asyncio.Event()
    thread_release = threading.Event()
    removing = asyncio.Event()
    removed = asyncio.Event()
    finish_cleanup = asyncio.Event()
    loop = asyncio.get_running_loop()
    conversations = FakeConversationStore()
    insert = conversations.create_conversation

    async def create_worktree(**kwargs: Any) -> _host_worktree.CreatedWorktree:
        if stage == "worktree":
            entered.set()
            await release.wait()
        return _host_worktree.CreatedWorktree("/repo-worktrees/new", "new")

    def create_conversation(**kwargs: Any) -> _FakeConversation:
        if stage == "insert":
            loop.call_soon_threadsafe(entered.set)
            assert thread_release.wait(5)
        return insert(**kwargs)

    async def project(*args: Any) -> None:
        if stage == "project":
            entered.set()
            await release.wait()

    async def presentation(*args: Any, **kwargs: Any) -> dict[str, str]:
        if stage == "presentation":
            entered.set()
            await release.wait()
        return {}

    async def remove(**kwargs: Any) -> None:
        assert kwargs["worktree_path"] == "/repo-worktrees/new"
        assert kwargs["delete_branch"] is True
        removing.set()
        await finish_cleanup.wait()
        removed.set()

    monkeypatch.setattr(_host_worktree, "create_worktree_on_host", create_worktree)
    monkeypatch.setattr(conversations, "create_conversation", create_conversation)
    monkeypatch.setattr(fire_mod, "_fire_project", project)
    monkeypatch.setattr(fire_mod, "_presentation_labels", presentation)
    monkeypatch.setattr(helpers, "_remove_session_worktree_best_effort", remove)
    deps = _deps(
        FakeScheduledTaskStore(),
        conversation_store=conversations,
        host_registry=FakeHostRegistry({"host_1"}),
    )
    task = _task(base_branch="HEAD")
    pending = asyncio.create_task(
        fire_mod._create_session(deps, task, labels=fire_mod._session_labels(task), workflow=None)
    )
    try:
        await asyncio.wait_for(entered.wait(), 5)
        pending.cancel()
        release.set()
        thread_release.set()
        await asyncio.wait_for(removing.wait(), 5)
        # A second cancellation must not interrupt the compensating host operation.
        pending.cancel()
        finish_cleanup.set()
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(pending, 5)
        assert removed.is_set()
        assert conversations.deleted == ["conv_1"]
    finally:
        release.set()
        thread_release.set()
        finish_cleanup.set()
        await asyncio.gather(pending, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(("spec_mode", "fires"), [(None, True), ("bypassPermissions", False)])
async def test_sdk_agent_default_mode_gates_the_fire(spec_mode: str | None, fires: bool) -> None:
    """A Claude SDK spec with no mode runs in auto; one set to bypassPermissions cannot fire."""
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task()})
    launch = AsyncMock()
    deps = _deps(
        store,
        conversation_store=conv_store,
        agent_store=FakeAgentStore({"ag_1": _FakeAgent("ag_1", bundle_location="ag_1/hash")}),
        agent_cache=FakeAgentCache(harness="claude-sdk", permission_mode=spec_mode),
    )

    on_fire = build_on_fire(deps, launch_dispatch=launch)
    await on_fire(0, "task_1")
    await _drain()

    if fires:
        assert len(conv_store.created) == 1
    else:
        launch.assert_not_awaited()
        assert conv_store.created == []
        assert store.runs[0]["error_code"] == "permission_mode_not_allowed"
        assert "spec sets permission mode 'bypassPermissions'" in store.runs[0]["error"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task_mode", "fires"),
    [(None, True), ("auto", False), ("bypassPermissions", True)],
)
async def test_sdk_agent_default_mode_gates_a_continued_session(
    task_mode: str | None, fires: bool
) -> None:
    """A continued session keeps the SDK spec's bypassPermissions default.

    SDK agents take no task mode at save, so the tasks with a mode were saved while the
    agent ran a native harness, and it was then reinstalled under the same id as this SDK
    agent. A task without a mode wakes the session in that default, as does one selecting
    an approval-skipping mode; ``auto`` asks for approval, so it is refused.
    """
    store = FakeScheduledTaskStore(rows={"task_1": _continuing_task(permission_mode=task_mode)})
    conv_store = _ExistingConversationStore(_continued_session())
    deps = _deps(
        store,
        conversation_store=conv_store,
        agent_store=FakeAgentStore({"ag_1": _FakeAgent("ag_1", bundle_location="ag_1/hash")}),
        agent_cache=FakeAgentCache(harness="claude-sdk", permission_mode="bypassPermissions"),
    )

    launched = await _fire_once(deps)

    if fires:
        assert [conv.id for conv in launched] == ["conv_prev"]
    else:
        assert launched == []
        assert store.runs[0]["error_code"] == "permission_mode_not_allowed"
        assert "spec sets permission mode 'bypassPermissions'" in store.runs[0]["error"]


_SESSION_APPROVAL_SKIPPING_MODE_CASES: list[
    tuple[dict[str, str], list[str] | None, str | None]
] = [
    ({}, None, None),
    ({"omnigent.claude_native.permission_mode": "auto"}, None, None),
    (
        {"omnigent.claude_native.permission_mode": "bypassPermissions"},
        None,
        "bypassPermissions",
    ),
    ({"omnigent.claude_native.permission_mode": "dontAsk"}, None, "dontAsk"),
    # The live label wins over the flags the session was launched with.
    (
        {"omnigent.claude_native.permission_mode": "auto"},
        ["--permission-mode", "bypassPermissions"],
        None,
    ),
    ({}, ["--permission-mode", "bypassPermissions"], "--permission-mode bypassPermissions"),
    ({}, ["--dangerously-skip-permissions"], "--dangerously-skip-permissions"),
    ({}, ["--yolo"], "--yolo"),
    (
        {},
        ["--dangerously-bypass-approvals-and-sandbox"],
        "--dangerously-bypass-approvals-and-sandbox",
    ),
    (
        {},
        ["--sandbox", "read-only", "--ask-for-approval", "never"],
        "--ask-for-approval never",
    ),
    ({}, ["--sandbox", "read-only", "--ask-for-approval", "on-request"], None),
    ({CODEX_NATIVE_BYPASS_SANDBOX_LABEL_KEY: "1"}, None, "bypass"),
    # The ``--option=value`` spelling launches the same mode.
    ({}, ["--permission-mode=bypassPermissions"], "--permission-mode bypassPermissions"),
    ({}, ["--permission-mode=dontAsk"], "--permission-mode dontAsk"),
    (
        {},
        ["--sandbox=read-only", "--ask-for-approval=never"],
        "--ask-for-approval never",
    ),
    ({}, ["--permission-mode=auto"], None),
    ({}, ["--sandbox=read-only", "--ask-for-approval=on-request"], None),
    # Check every argument, including repeated options and text after a separator.
    *(
        ({}, launch_args, expected)
        for option, bypass, safe in (
            ("--permission-mode", "bypassPermissions", "auto"),
            ("--permission-mode", "dontAsk", "auto"),
            ("--permission-mode", "dangerous", "auto"),
            ("--ask-for-approval", "never", "on-request"),
        )
        for launch_args, expected in (
            (["--", f"{option}={bypass}"], f"{option} {bypass}"),
            (["--", option, bypass], f"{option} {bypass}"),
            ([f"{option}={bypass}", f"{option}={safe}"], f"{option} {bypass}"),
            ([option, bypass, option, safe], f"{option} {bypass}"),
            ([f"{option}={bypass}", option, safe], f"{option} {bypass}"),
            ([option, bypass, f"{option}={safe}"], f"{option} {bypass}"),
        )
    ),
    *(
        ({}, ["--", flag], flag)
        for flag in (
            "--dangerously-skip-permissions",
            "--dangerously-bypass-approvals-and-sandbox",
            "--yolo",
        )
    ),
    (
        {},
        ["--sandbox=danger-full-access", "--ask-for-approval=never", "--sandbox=read-only"],
        "--sandbox danger-full-access --ask-for-approval never",
    ),
    (
        {},
        [
            "--sandbox",
            "danger-full-access",
            "--ask-for-approval",
            "never",
            "--sandbox",
            "read-only",
        ],
        "--sandbox danger-full-access --ask-for-approval never",
    ),
    (
        {},
        ["--append-system-prompt", "--", "--permission-mode", "bypassPermissions"],
        "--permission-mode bypassPermissions",
    ),
    # A consumed permission token remains a known fail-closed false refusal.
    (
        {},
        ["--append-system-prompt", "--permission-mode=bypassPermissions"],
        "--permission-mode bypassPermissions",
    ),
    (
        {},
        ["--ask-for-approval", "never", "--ask-for-approval", "on-request", "-a", "never"],
        "--ask-for-approval never",
    ),
    # Other options keep their values intact, even when they look like flags.
    ({}, ["--append-system-prompt=--dangerously-skip-permissions"], None),
    ({}, ["--system-prompt=--yolo"], None),
    (
        {"omnigent.claude_native.permission_mode": "auto"},
        ["--permission-mode=bypassPermissions"],
        None,
    ),
]


@pytest.mark.parametrize(
    ("labels", "launch_args", "expected"), _SESSION_APPROVAL_SKIPPING_MODE_CASES
)
def test_session_approval_skipping_mode(
    labels: dict[str, str], launch_args: list[str] | None, expected: str | None
) -> None:
    conv = SimpleNamespace(
        labels=labels, terminal_launch_args=launch_args, harness_override=None, agent_id=None
    )

    assert fire_mod.session_approval_skipping_mode(conv) == expected


@pytest.mark.parametrize(
    ("launch_args", "expected"),
    [
        (["--permission-mode=bypassPermissions"], True),
        (["--permission-mode=dontAsk"], True),
        (["--ask-for-approval=never"], True),
        (["-a", "never"], True),
        # Codex's own reading: legacy Full Access, typed flags winning, and TOML comments.
        (["-c", 'default_permissions=":danger-full-access"'], True),
        (["-a", "never", "-c", 'approval_policy="on-request"'], True),
        (["-c", 'approval_policy="never" # note'], True),
        (["-a", "on-request"], False),
        # Config too deeply nested for the parser counts as skipping, instead of raising.
        (["-c", "network.example=" + "[" * 500 + "0" + "]" * 500], True),
        # A file profile's policy is only known at launch, so it counts as skipping.
        (["--profile", "open"], True),
        (["--ask-for-approval", "never", "--ask-for-approval", "on-request", "-a", "never"], True),
        (["--permission-mode=auto"], False),
        (["--append-system-prompt=--dangerously-skip-permissions"], False),
    ],
)
def test_launch_args_skip_approval_reads_permission_spellings(
    launch_args: list[str], expected: bool
) -> None:
    assert fire_mod.launch_args_skip_approval(launch_args) is expected


def test_session_approval_skipping_mode_never_misses_main() -> None:
    for _, launch_args, _ in _SESSION_APPROVAL_SKIPPING_MODE_CASES:
        # Compare the argument rules without live labels overriding either result.
        args = launch_args or []
        main_refuses = any(
            fire_mod.launch_args_contain(args, needle)
            for needle in fire_mod._APPROVAL_SKIPPING_LAUNCH_ARGS
        )
        if main_refuses:
            conv = SimpleNamespace(
                labels={}, terminal_launch_args=launch_args, harness_override=None, agent_id=None
            )
            assert fire_mod.session_approval_skipping_mode(conv) is not None, launch_args


@pytest.mark.parametrize(
    "scheduled,label", [(False, "Run time"), (True, "Scheduled occurrence time")]
)
def test_unattended_run_note_opens_with_the_run_time_in_utc(scheduled: bool, label: str) -> None:
    # Delayed scheduled prompts must distinguish occurrence time from delivery time.
    note = fire_mod.unattended_run_note(
        1_794_895_414.9, **({"scheduled": True} if scheduled else {})
    )

    assert note == fire_mod.UNATTENDED_RUN_NOTE.replace(
        "<omnigent-automation-context>\n",
        f"<omnigent-automation-context>\n{label}: 2026-11-17T06:03:34Z (Unix time 1794895414).\n",
    )


def test_trigger_note_is_the_note_the_web_hides() -> None:
    """The chat hides the trigger check's note only by this exact text."""
    web_note = Path(__file__).resolve().parents[3] / "web/src/lib/systemMessage.ts"
    if not web_note.exists():
        pytest.skip("web/src is not in this checkout")
    source = web_note.read_text()
    earlier = re.search(
        r"EARLIER_AUTOMATION_CONTEXT_NOTES: readonly string\[\] = \[\n  \"(.*)\",\n\];",
        source,
    ).group(1)
    earlier = earlier.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
    assert earlier == fire_mod.TRIGGER_UNATTENDED_RUN_NOTE

    current = re.search(r"export const AUTOMATION_CONTEXT_NOTE =\n  \"(.*)\";\n", source).group(1)
    current = current.replace('\\"', '"').replace("\\n", "\n").replace("\\\\", "\\")
    assert current == fire_mod.UNATTENDED_RUN_NOTE


@pytest.mark.parametrize("trigger", [False, True])
def test_task_event_note_by_automation_kind(
    monkeypatch: pytest.MonkeyPatch, trigger: bool
) -> None:
    """A trigger check's message carries the note without the journal steps."""
    monkeypatch.setattr(fire_mod.time, "time", lambda: 1_794_895_414.9)
    trigger_body = "This automation watches Jira and starts one Omnigent session"
    task = _task(
        prompt=(TRIGGER_HEADER + trigger_body) if trigger else "do the thing",
        session_mode="continue",
    )

    [block] = fire_mod._task_event(task).data["content"]

    expected_note = fire_mod.unattended_run_note(1_794_895_414, trigger_check=trigger)
    assert block["text"] == f"{trigger_body if trigger else 'do the thing'}\n\n{expected_note}"
    assert ("sys_journal_read" in block["text"]) is not trigger


def test_new_session_run_titles_carry_the_fire_time_in_the_task_timezone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # 2026-11-13 17:05 UTC.
    monkeypatch.setattr(fire_mod.time, "time", lambda: 1_794_589_500.0)

    assert fire_mod._scheduled_session_title(_task(name="NHPC rollout check")) == (
        "NHPC rollout check (2026-11-13 17:05)"
    )
    assert fire_mod._scheduled_session_title(
        _task(name="NHPC rollout check", timezone="America/Los_Angeles")
    ) == ("NHPC rollout check (2026-11-13 09:05)")
    assert fire_mod._scheduled_session_title(_task(timezone="Not/AZone")) == (
        "nightly (2026-11-13 17:05)"
    )
    # A continued session spans many runs, so one run's time would mislabel it.
    assert fire_mod._scheduled_session_title(_task(session_mode="continue")) == "nightly"


# ── Runs that start from a copy of a session ───────────────────────────────


def test_a_factory_slack_manager_run_sends_the_sender_note_with_its_saved_prompt() -> None:
    """Sender facts and the forward rules reach a Slack manager at run time, so its saved
    prompt never changes."""
    from omnigent.factory.beta.slack_manager import manager_configuration
    from omnigent.factory.slack_trigger import MANAGER_FORWARD_NOTE, MANAGER_SENDER_FACTS_NOTE

    saved = manager_configuration("1" * 32, "2" * 32, "C0FORWARD")["prompt"]
    text = fire_mod._task_event(_task(prompt=saved)).data["content"][0]["text"]
    assert "omnigent-trigger" not in text
    assert text.startswith("This automation watches Slack")
    assert text.index(MANAGER_SENDER_FACTS_NOTE) < text.index("<omnigent-automation-context>")
    assert text.index(MANAGER_FORWARD_NOTE) < text.index("<omnigent-automation-context>")


def test_a_run_from_a_session_sends_its_instructions_or_the_opener_when_empty() -> None:
    assert run_prompt_text(_task(prompt="Do the work.")) == "Do the work."
    assert run_prompt_text(_task(source_session_id="conv_source", prompt=" ")) == (
        "Perform the task from this conversation again."
    )
    assert run_prompt_text(_task(source_session_id="conv_source", prompt=" Do it ")) == "Do it"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("role", "mode", "harness", "spec_mode", "refused", "override"),
    [
        (False, None, "claude-native", None, False, None),
        (False, "bypassPermissions", "claude-native", None, False, None),
        (True, None, "claude-native", None, False, None),
        (True, "default", "claude-native", None, False, None),
        (True, "bypassPermissions", "claude-native", None, True, None),
        (True, "default", "claude-native", "bypassPermissions", True, None),
        (True, None, "cursor-native", None, True, None),
        (True, "ask", "cursor-native", None, False, None),
        (True, "read-only", "codex-native", None, False, None),
        pytest.param(
            True,
            "default",
            "claude-native",
            None,
            False,
            "codex-native",
            id="role-source-override",
        ),
        pytest.param(
            False, None, "claude-sdk", None, False, "codex-native", id="sdk-source-override"
        ),
        pytest.param(
            False, None, "kiro-native", None, True, "codex-native", id="unsupported-native"
        ),
    ],
)
async def test_a_run_starts_from_a_copy_of_the_source_session(
    role: bool,
    mode: str | None,
    harness: str,
    spec_mode: str | None,
    refused: bool,
    override: str | None,
) -> None:
    from omnigent.factory.role_launch import role_permission_args
    from omnigent.stores.conversation_store import ROLE_APPROVAL_REQUIRED_LABEL_KEY

    conv_store = FakeConversationStore()
    labels = {ROLE_APPROVAL_REQUIRED_LABEL_KEY: "1"} if role else {}
    conv_store.get_conversation = lambda conversation_id: _FakeConversation(  # type: ignore[method-assign]
        id=conversation_id, agent_id="ag_1", labels=labels, harness_override=override
    )
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(source_session_id="conv_source", permission_mode=mode)}
    )
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv)

    on_fire = build_on_fire(
        _deps(
            store,
            conversation_store=conv_store,
            agent_store=FakeAgentStore({"ag_1": _FakeAgent("ag_1", bundle_location="ag_1/hash")}),
            agent_cache=FakeAgentCache(
                harness, permission_mode=spec_mode, executor_type="omnigent"
            ),
        ),
        launch_dispatch=_launch,
    )
    await on_fire(0, "task_1")
    await _drain()

    assert conv_store.created == []
    if refused:
        assert conv_store.forked == [] and conv_store.host_bindings == [] and launched == []
        assert [(run["status"], run["error_code"]) for run in store.runs] == [
            (
                "failed",
                "permission_mode_not_allowed" if role else "source_session_incompatible",
            )
        ]
        return
    (fork,) = conv_store.forked
    if role:
        assert fork["extra_labels"][ROLE_APPROVAL_REQUIRED_LABEL_KEY] == "1"
        assert fork["override_terminal_launch_args"] == role_permission_args(harness, mode)
    assert not any(update.get("harness_override") for update in conv_store.updated)
    assert (fork["source_id"], fork["agent_id"]) == ("conv_source", "ag_1")
    assert fork["title"].startswith("nightly (")
    # The run rebuilds its native transcript from its own copy, never another session's file.
    assert fork["resume_source_native_session"] is False
    assert fork["carry_history_into_native"] is (harness != "claude-sdk")
    # It plans its own work: the source's journal stays behind.
    assert fork["copy_journal"] is False
    assert {
        FORK_SOURCE_EXTERNAL_SESSION_LABEL_KEY,
        FORK_SOURCE_LABEL_KEY,
        SCHEDULED_TASK_SOURCE_LABEL_KEY,
    } <= fork["dropped_label_keys"]
    assert fork["extra_labels"][SCHEDULED_TASK_ORIGIN_LABEL_KEY] == "task_1"
    assert fork["override_terminal_launch_args_set"] is True
    # The copy is bound where the run executes before it launches.
    assert conv_store.host_bindings == [("conv_1", "host_1", "/repo", None)]
    assert [conv.id for conv in launched] == ["conv_1"]
    assert [run["status"] for run in store.runs] == ["running"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("task_services", "dropped", "added"),
    [
        (("github",), {"omnigent.mcp_service.slack"}, {"omnigent.mcp_service.github": "1"}),
        ((), set(), {}),
    ],
    ids=["task-selection-replaces", "no-task-selection-keeps-the-copy"],
)
async def test_a_copied_run_uses_the_task_mcp_services_instead_of_the_source(
    task_services: tuple[str, ...], dropped: set[str], added: dict[str, str]
) -> None:
    conv_store = FakeConversationStore()
    conv_store.get_conversation = lambda conversation_id: _FakeConversation(  # type: ignore[method-assign]
        id=conversation_id, agent_id="ag_1", labels={"omnigent.mcp_service.slack": "1"}
    )
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(source_session_id="conv_source", mcp_services=task_services)}
    )

    async def _launch(conv: Any, task: Any) -> None:
        pass

    await build_on_fire(_deps(store, conversation_store=conv_store), launch_dispatch=_launch)(
        0, "task_1"
    )
    await _drain()

    (fork,) = conv_store.forked
    assert ("omnigent.mcp_service.slack" in fork["dropped_label_keys"]) == bool(dropped)
    assert added.items() <= fork["extra_labels"].items()


class _ListLabelSelection:
    """A deployment that keeps the whole selection, even an empty one, in one label."""

    def __init__(self, key: str = "deployment.mcp_services") -> None:
        self.key = key

    async def validate(self, *args: Any, **kwargs: Any) -> tuple[str, ...]:
        raise AssertionError("firing does not revalidate")

    def session_labels(self, services: Sequence[str]) -> dict[str, str]:
        return {self.key: json.dumps(list(services))}

    def selected_services(self, labels: Mapping[str, str]) -> tuple[str, ...]:
        return tuple(json.loads(labels.get(self.key, "[]")))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("source_labels", "task_services", "written"),
    [
        ({"deployment.mcp_services": '["slack"]'}, ("github",), '["github"]'),
        ({"deployment.mcp_services": '["slack"]'}, (), None),
        # A registry selection the task's provider can't read is replaced too.
        ({"omnigent.mcp_service.slack": "1"}, ("github",), '["github"]'),
    ],
    ids=["task-selection-replaces", "no-task-selection-keeps-the-copy", "replaces-a-registry-one"],
)
async def test_a_copied_run_keeps_its_source_selection_unless_the_task_has_one(
    source_labels: dict[str, str], task_services: tuple[str, ...], written: str | None
) -> None:
    selection = _ListLabelSelection()
    conv_store = FakeConversationStore()
    conv_store.get_conversation = lambda conversation_id: _FakeConversation(  # type: ignore[method-assign]
        id=conversation_id, agent_id="ag_1", labels=source_labels
    )
    store = FakeScheduledTaskStore(
        rows={
            "task_1": _task(
                source_session_id="conv_source",
                mcp_services=task_services,
                execution_target="managed_sandbox",
            )
        }
    )

    async def _launch(conv: Any, task: Any) -> None:
        pass

    deps = _deps(
        store,
        conversation_store=conv_store,
        permission_store=FakePermissionStore(),
        sandbox_config=_FakeSandboxConfig(mcp_selection=selection),
    )
    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()

    (fork,) = conv_store.forked
    # The copy's own selection survives unless the task writes its selection over it.
    assert (set(source_labels) <= fork["dropped_label_keys"]) == (written is not None)
    assert fork["extra_labels"].get(selection.key) == written


@pytest.mark.asyncio
async def test_a_run_leaves_out_the_turn_running_in_its_source() -> None:
    conv_store = FakeConversationStore()

    def _message(response_id: str, role: str) -> SimpleNamespace:
        return SimpleNamespace(
            type="message",
            status="completed",
            response_id=response_id,
            data=SimpleNamespace(role=role),
        )

    # Newest first: the running turn's progress text is stored as a completed message too.
    page = SimpleNamespace(
        data=[
            _message("resp_active", "assistant"),
            _message("resp_active", "user"),
            _message("resp_done", "assistant"),
        ],
        has_more=False,
        last_id=None,
    )
    conv_store.list_items = lambda conversation_id, **kwargs: page  # type: ignore[method-assign]
    conv_store.get_conversation = lambda conversation_id: _FakeConversation(  # type: ignore[method-assign]
        id=conversation_id,
        agent_id="ag_1",
        live_status="running" if conversation_id == "conv_source" else None,
    )
    store = FakeScheduledTaskStore(rows={"task_1": _task(source_session_id="conv_source")})

    async def _launch(conv: Any, task: Any) -> None:
        pass

    deps = _deps(store, conversation_store=conv_store)
    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()

    (fork,) = conv_store.forked
    assert fork["up_to_response_id"] == "resp_done"


@pytest.mark.asyncio
async def test_a_run_whose_source_has_no_finished_reply_in_reach_copies_nothing() -> None:
    conv_store = FakeConversationStore()
    # A turn longer than the cutoff search reaches, with no finished reply in it.
    tool_call = SimpleNamespace(
        type="function_call", status="completed", response_id="resp_active", data=None
    )
    endless = SimpleNamespace(data=[tool_call] * 100, has_more=True, last_id="item_last")
    conv_store.list_items = lambda conversation_id, **kwargs: endless  # type: ignore[method-assign]
    store = FakeScheduledTaskStore(rows={"task_1": _task(source_session_id="conv_source")})
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv)

    on_fire = build_on_fire(_deps(store, conversation_store=conv_store), launch_dispatch=_launch)
    await on_fire(0, "task_1")
    await _drain()

    # Without a cutoff the copy would take the unfinished turn, so the run stops instead.
    assert conv_store.forked == [] and launched == []
    (run,) = store.runs
    assert (run["status"], run.get("error_code")) == ("failed", "source_session_incompatible")


@pytest.mark.asyncio
@pytest.mark.parametrize(("agent_id", "keeps_binding"), [("ag_1", True), ("ag_2", False)])
async def test_a_run_on_another_agent_leaves_the_copys_provider_binding(
    agent_id: str, keeps_binding: bool
) -> None:
    conv_store = FakeConversationStore()  # the copy runs ag_1
    agents = FakeAgentStore({"ag_1": _FakeAgent("ag_1"), "ag_2": _FakeAgent("ag_2")})
    store = FakeScheduledTaskStore(
        rows={"task_1": _task(source_session_id="conv_source", agent_id=agent_id)}
    )

    async def _launch(conv: Any, task: Any) -> None:
        pass

    deps = _deps(store, conversation_store=conv_store, agent_store=agents)
    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()

    (fork,) = conv_store.forked
    assert fork["agent_id"] == agent_id
    assert fork["copy_inference_snapshot"] is keeps_binding


@pytest.mark.asyncio
async def test_a_run_copy_that_cannot_bind_its_host_is_deleted() -> None:
    conv_store = FakeConversationStore()

    class _LastRowsFileStore:
        def list(self, session_id: str, **kwargs: Any) -> SimpleNamespace:
            return SimpleNamespace(data=[], has_more=False, last_id=None)

        def delete_all_for_session(self, session_id: str) -> list[str]:
            return ["blob_orphaned"]

    class _FailingArtifactStore:
        def delete(self, key: str) -> None:
            raise OSError("storage unavailable")

    def _no_host(*args: Any, **kwargs: Any) -> None:
        raise RuntimeError("host binding failed")

    conv_store.set_host_id = _no_host  # type: ignore[method-assign]
    store = FakeScheduledTaskStore(rows={"task_1": _task(source_session_id="conv_source")})
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv)

    deps = _deps(
        store,
        conversation_store=conv_store,
        file_store=_LastRowsFileStore(),
        artifact_store=_FailingArtifactStore(),
    )
    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()

    # The copy was made before the bind failed, so the run deletes it rather than orphan
    # it, even when a blob only it still used won't delete.
    assert [fork["source_id"] for fork in conv_store.forked] == ["conv_source"]
    assert conv_store.deleted == ["conv_1"]
    assert launched == []
    assert [run["status"] for run in store.runs] == ["failed"]


@pytest.mark.asyncio
async def test_a_run_copies_no_attachment_the_deployment_now_refuses(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    class _OneZipFileStore:
        def list(self, session_id: str, **kwargs: Any) -> SimpleNamespace:
            stored = StoredFile(
                id="f" * 32, created_at=1, filename="bundle.zip", bytes=5, session_id=session_id
            )
            return SimpleNamespace(data=[stored], has_more=False, last_id=stored.id)

    # The policy tightened after the automation was created.
    monkeypatch.setattr(
        "omnigent.server.server_config.load_server_config",
        lambda: {"filesystem_attachment_denied_extensions": ["zip"]},
    )
    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(source_session_id="conv_source")})
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv)

    deps = _deps(
        store,
        conversation_store=conv_store,
        file_store=_OneZipFileStore(),
        artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
    )
    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()

    # Refused before the run's session exists.
    assert conv_store.forked == [] and launched == []
    (run,) = store.runs
    assert (run["status"], run.get("error_code")) == ("failed", "source_session_incompatible")
    assert "not accepted" in run["error"]


@pytest.mark.asyncio
async def test_a_run_needs_an_agent_that_opens_the_files_its_source_gained(tmp_path: Path) -> None:
    from omnigent.entities import MessageData

    class _ZipFileStore:
        def list(self, session_id: str, **kwargs: Any) -> SimpleNamespace:
            stored = StoredFile(
                id="f" * 32, created_at=1, filename="bundle.zip", bytes=5, session_id=session_id
            )
            return SimpleNamespace(data=[stored], has_more=False, last_id=stored.id)

    def _message(role: str, content: list[dict[str, str]]) -> SimpleNamespace:
        data = MessageData(role=role, content=content, agent=None if role == "user" else "pi")
        return SimpleNamespace(
            type="message", status="completed", response_id="resp_zip", data=data
        )

    conv_store = FakeConversationStore()
    # Attached in the source after the automation was created, and answered there.
    page = SimpleNamespace(
        data=[
            _message("assistant", [{"type": "output_text", "text": "Read it"}]),
            _message("user", [{"type": "input_file", "file_id": "f" * 32}]),
        ],
        has_more=False,
        last_id=None,
    )
    conv_store.list_items = lambda conversation_id, **kwargs: page  # type: ignore[method-assign]
    store = FakeScheduledTaskStore(rows={"task_1": _task(source_session_id="conv_source")})
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv)

    deps = _deps(
        store,
        conversation_store=conv_store,
        file_store=_ZipFileStore(),
        artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
    )
    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()

    # The task's agent can't open files, so the run stops before copying anything.
    assert conv_store.forked == [] and launched == []
    (run,) = store.runs
    assert (run["status"], run.get("error_code")) == ("failed", "source_session_incompatible")
    assert "bundle.zip" in run["error"]


@pytest.mark.asyncio
async def test_a_run_copy_that_cannot_take_every_file_is_deleted(tmp_path: Path) -> None:
    class _FailingRowFileStore:
        def list(self, session_id: str, **kwargs: Any) -> SimpleNamespace:
            stored = StoredFile(
                id="f" * 32, created_at=1, filename="notes.txt", bytes=5, session_id=session_id
            )
            return SimpleNamespace(data=[stored], has_more=False, last_id=stored.id)

        def create(self, **kwargs: Any) -> None:
            raise RuntimeError("database unavailable")

        def delete_all_for_session(self, session_id: str) -> list[str]:
            return []

    conv_store = FakeConversationStore()
    store = FakeScheduledTaskStore(rows={"task_1": _task(source_session_id="conv_source")})
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv)

    deps = _deps(
        store,
        conversation_store=conv_store,
        file_store=_FailingRowFileStore(),
        artifact_store=LocalArtifactStore(str(tmp_path / "artifacts")),
    )
    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()

    # The copy's history names a file it lacks, so the run deletes the copy and fails.
    assert [fork["source_id"] for fork in conv_store.forked] == ["conv_source"]
    assert conv_store.deleted == ["conv_1"] and launched == []
    (run,) = store.runs
    assert (run["status"], run.get("error_code")) == ("failed", "session_create_failed")


@pytest.mark.asyncio
async def test_a_deleted_source_session_fails_the_run_and_pauses_the_task() -> None:
    conv_store = FakeConversationStore()
    conv_store.get_conversation = lambda conversation_id: None  # type: ignore[method-assign]
    store = FakeScheduledTaskStore(rows={"task_1": _task(source_session_id="conv_source")})
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv)

    on_fire = build_on_fire(_deps(store, conversation_store=conv_store), launch_dispatch=_launch)
    await on_fire(0, "task_1")
    await _drain()

    assert conv_store.forked == [] and launched == []
    (run,) = store.runs
    assert (run["status"], run.get("error_code")) == ("failed", "source_session_missing")
    assert {"id": "task_1", "state": "paused"} in store.updates


_WORKFLOW_STEPS = [
    {"id": "explore", "name": "Explore"},
    {"id": "fix", "name": "Fix", "depends_on": ["explore"]},
]


def _workflows_on(enabled: bool = True, *, serving_capacity: bool = False) -> SimpleNamespace:
    """An ``app.state`` whose server enables workflows, or disables them."""
    features = "workflows" if enabled else "-workflows"
    if serving_capacity:
        features += ",serving_capacity"
    return SimpleNamespace(feature_flags=resolve_feature_flags({"OMNIGENT_FEATURES": features}))


def _workflow_prompt(workflow_id: str) -> str:
    return f'/workflow Run the saved workflow "Triage" (ID {workflow_id}).\n\nOnly bugs'


_SQL_HOST_ID = "a" * 32


def _sql_agent() -> FakeAgentStore:
    """An agent store whose one agent has an ID the SQL conversation store accepts."""
    agent_id = generate_agent_id()
    return FakeAgentStore({agent_id: _FakeAgent(agent_id)})


@pytest.mark.asyncio
@pytest.mark.parametrize("execution_target", ["connected_host", "managed_sandbox"])
async def test_each_run_of_a_workflow_automation_starts_as_a_run_of_the_workflow(
    db_uri: str, execution_target: str
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    workflow = open_workflow_store(conversations).create(
        user_id=None, name="Triage", description="Triage the queue", steps=_WORKFLOW_STEPS
    )
    journal = open_journal_store(conversations)
    assert journal is not None
    agents = _sql_agent()
    store = FakeScheduledTaskStore(
        rows={
            "task_1": _task(
                prompt=_workflow_prompt(workflow.id),
                execution_target=execution_target,
                agent_id=next(iter(agents.agents)),
                host_id=_SQL_HOST_ID,
            )
        }
    )
    plans_at_launch: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        plans_at_launch.append(journal.current_workflow_run(conv.id))

    deps = _deps(
        store,
        agent_store=agents,
        conversation_store=conversations,
        host_registry=FakeHostRegistry({_SQL_HOST_ID}),
        sandbox_config=_FakeSandboxConfig(),
        app_state=_workflows_on(),
    )
    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()
    await build_run_now(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()

    # Each run, scheduled or run now, has its own session, which started as a run of the
    # workflow before its prompt went in.
    assert [run["status"] for run in store.runs] == ["running", "running"]
    assert len({plan.conversation_id for plan in plans_at_launch}) == 2
    for run, plan in zip(store.runs, plans_at_launch, strict=True):
        session = conversations.get_conversation(plan.conversation_id)
        assert session is not None
        assert plan.workflow_id == workflow.id
        assert (plan.content["name"], plan.content["source"]) == ("Triage", "workflow")
        assert plan.content["steps"] == workflow.steps
        assert plan.scheduled_task_run_id == session.labels[SCHEDULED_TASK_RUN_LABEL_KEY]
        assert session.labels[SCHEDULED_TASK_RUN_LABEL_KEY] == run["run_id"]
    # The workflow's page lists both runs.
    listed = journal.list_workflow_runs(workflow.id, limit=10, before=None)
    assert {plan.conversation_id for plan in listed.plans} == {
        plan.conversation_id for plan in plans_at_launch
    }


@pytest.mark.asyncio
async def test_a_prompt_rewritten_without_its_stored_workflow_runs_as_written(
    db_uri: str,
) -> None:
    """A server that doesn't store workflows rewrote the prompt, so it runs no workflow."""
    conversations = SqlAlchemyConversationStore(db_uri)
    workflow = open_workflow_store(conversations).create(
        user_id=None, name="Triage", description="Triage the queue", steps=_WORKFLOW_STEPS
    )
    journal = open_journal_store(conversations)
    assert journal is not None
    agents = _sql_agent()
    store = FakeScheduledTaskStore(
        rows={
            "task_1": _task(
                prompt="Summarize overnight activity",
                workflow_id=workflow.id,
                agent_id=next(iter(agents.agents)),
                host_id=_SQL_HOST_ID,
            )
        }
    )
    plans_at_launch: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        plans_at_launch.append(journal.current_workflow_run(conv.id))

    deps = _deps(
        store,
        agent_store=agents,
        conversation_store=conversations,
        host_registry=FakeHostRegistry({_SQL_HOST_ID}),
        sandbox_config=_FakeSandboxConfig(),
        app_state=_workflows_on(),
    )
    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()

    assert [run["status"] for run in store.runs] == ["running"]
    assert plans_at_launch == [None]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("problem", "error_code", "paused"),
    [
        ("deleted", "workflow_missing", True),
        ("disabled", "workflows_disabled", False),
        ("draft", "workflow_invalid", False),
        ("plan_write", "workflow_plan_failed", False),
    ],
)
async def test_a_workflow_automation_that_cannot_start_its_workflow_fails_its_run(
    db_uri: str,
    monkeypatch: pytest.MonkeyPatch,
    problem: str,
    error_code: str,
    paused: bool,
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    workflows = open_workflow_store(conversations)
    assert workflows is not None
    workflow = workflows.create(
        user_id=None,
        name="Triage",
        description="Triage the queue",
        steps=[] if problem == "draft" else _WORKFLOW_STEPS,
    )
    if problem == "deleted":
        assert workflows.delete(workflow.id, user_id=None)
    if problem == "plan_write":
        journal = open_journal_store(conversations)

        def refuse_append(*args: Any, **kwargs: Any) -> None:
            # A storage failure the journal doesn't translate into its own errors.
            raise RuntimeError("database is locked")

        monkeypatch.setattr(journal, "append", refuse_append)
    agents = _sql_agent()
    store = FakeScheduledTaskStore(
        rows={
            "task_1": _task(
                prompt=_workflow_prompt(workflow.id),
                agent_id=next(iter(agents.agents)),
                host_id=_SQL_HOST_ID,
            )
        }
    )
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv)

    deps = _deps(
        store,
        agent_store=agents,
        conversation_store=conversations,
        host_registry=FakeHostRegistry({_SQL_HOST_ID}),
        app_state=_workflows_on(problem != "disabled"),
    )
    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()

    (run,) = store.runs
    assert (run["status"], run.get("error_code")) == ("failed", error_code)
    # The run's failure shows the owner no storage internals.
    assert "database is locked" not in run["error"]
    assert launched == []
    # No session is left behind: none started, or the one whose plan failed is gone.
    assert conversations.list_conversations(limit=10).data == []
    assert ({"id": "task_1", "state": "paused"} in store.updates) is paused


@pytest.mark.asyncio
@pytest.mark.parametrize("revocation", ["between-fires", "legacy-grace", "claimed-grace"])
async def test_a_workflow_automation_stops_once_its_shared_workflow_is_unshared(
    db_uri: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    revocation: str,
) -> None:
    conversations = SqlAlchemyConversationStore(db_uri)
    permissions = SqlAlchemyPermissionStore(db_uri)
    for user_id in ("alice@example.com", "bob@example.com"):
        permissions.ensure_user(user_id)
    workflows = open_workflow_store(conversations)
    assert workflows is not None
    workflow = workflows.create(
        user_id="alice@example.com",
        name="Triage",
        description="Triage the queue",
        steps=_WORKFLOW_STEPS,
    )
    permissions.grant_for_workflow("bob@example.com", workflow.id, LEVEL_READ)
    journal = open_journal_store(conversations)
    assert journal is not None
    if revocation != "between-fires":
        # A reconnect must not preserve a workflow grant revoked while the run waited.
        from omnigent.db.utils import builtin_agent_id
        from omnigent.native.native_coding_agents import CODEX_NATIVE_AGENT_NAME
        from omnigent.runtime.agent_cache import AgentCache
        from omnigent.server.app import _ensure_default_native_agents
        from omnigent.server.host_registry import HostRegistry
        from omnigent.server.scheduled.dispatch_scheduler import StartupLease
        from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
        from omnigent.stores.artifact_store.local import LocalArtifactStore
        from omnigent.stores.host_store import HostStore
        from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
            SqlAlchemyScheduledTaskStore,
        )
        from tests._helpers.polling import poll_until_async
        from tests.server.scheduled.test_scheduler import FakeClock
        from tests.server.test_host_registry import FakeWebSocket, _make_hello

        agents = SqlAlchemyAgentStore(db_uri)
        artifacts = LocalArtifactStore(str(tmp_path / "artifacts"))
        cache = AgentCache(artifact_store=artifacts, cache_dir=tmp_path / "cache")
        _ensure_default_native_agents(agents, artifacts, cache)
        tasks = SqlAlchemyScheduledTaskStore(db_uri)
        tasks.configure_dispatch(revocation == "claimed-grace")
        task = tasks.create(
            uuid.uuid4().hex,
            "Shared workflow",
            _workflow_prompt(workflow.id),
            "FREQ=HOURLY",
            "bob@example.com",
            builtin_agent_id(CODEX_NATIVE_AGENT_NAME),
            "UTC",
            host_id=_SQL_HOST_ID,
            workspace="/repo",
        )
        clock = FakeClock(task.next_run_at or task.created_at)
        waiting = asyncio.Event()

        def monotonic():
            waiting.set()
            return clock.now()

        monkeypatch.setattr(fire_mod, "time", SimpleNamespace(time=clock.now, monotonic=monotonic))
        hosts = HostStore(db_uri)
        hosts.upsert_on_connect(_SQL_HOST_ID, "workflow-host", "bob@example.com")
        hosts.set_offline(_SQL_HOST_ID)
        registry = HostRegistry()
        deps = FireDeps(
            scheduled_task_store=tasks,
            agent_store=agents,
            conversation_store=conversations,
            permission_store=permissions,
            host_store=hosts,
            host_registry=registry,
            agent_cache=cache,
            artifact_store=artifacts,
            app_state=_workflows_on(serving_capacity=True),
            host_reconnect_grace_s=180,
        )
        launched = []
        claimed_fire = None
        peer = None
        try:
            if revocation == "claimed-grace":
                run = tasks.claim_scheduled_run(
                    task,
                    now=int(clock.now()),
                    next_run_at=int(clock.now()) + 3600,
                    host_id=_SQL_HOST_ID,
                    lease_seconds=120,
                )
                lease = StartupLease(tasks, run, now=clock.now, lease_seconds=120)
                claimed_fire = asyncio.create_task(
                    fire_mod.ClaimedRunExecutor(deps, now=clock.now).fire(task, lease)
                )
            else:
                await build_on_fire(deps)(task.workspace_id, task.id)
            await poll_until_async(
                lambda: (
                    waiting.is_set()
                    or any(run.status == "failed" for run in tasks.list_runs(task.id)[0])
                ),
                timeout_s=10,
                interval_s=0.01,
            )
            assert waiting.is_set(), "The shared workflow never reached reconnect grace"
            assert permissions.revoke_for_workflow("bob@example.com", workflow.id)
            clock.advance(1)
            hosts.upsert_on_connect(_SQL_HOST_ID, "workflow-host", "bob@example.com")
            conn = registry.register(
                _SQL_HOST_ID, FakeWebSocket(), _make_hello(), owner="bob@example.com"
            )

            async def host_peer():
                while True:
                    outbound = await conn.outbound_queue.get()
                    if outbound is None:
                        return
                    frame = json.loads(outbound.data)
                    if frame["kind"] == "host.stat":
                        conn.pending_stats[frame["request_id"]].set_result(
                            {
                                "status": "ok",
                                "exists": True,
                                "type": "directory",
                                "canonical_path": "/repo",
                            }
                        )
                    elif frame["kind"] == "host.launch_runner":
                        launched.append(frame)
                        return

            peer = asyncio.create_task(host_peer())
            await poll_until_async(
                lambda: (
                    bool(launched)
                    or any(run.status == "failed" for run in tasks.list_runs(task.id)[0])
                ),
                timeout_s=10,
                interval_s=0.01,
            )
            assert not launched, "Launch proceeded after its workflow grant was revoked"
            # The failed run is visible before the separate pause write completes.
            await asyncio.wait_for(
                claimed_fire if claimed_fire is not None else _drain(), timeout=10
            )
            (run,) = tasks.list_runs(task.id)[0]
            assert (run.status, run.error_code) == ("failed", "workflow_missing")
            assert tasks.get(task.id).state == "paused"
            assert conversations.list_conversations(limit=10).data == []
        finally:
            registry.deregister(_SQL_HOST_ID)
            pending = list(fire_mod._PENDING_FIRES)
            if claimed_fire is not None:
                pending.append(claimed_fire)
            if peer is not None:
                pending.append(peer)
            for active in pending:
                active.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        return
    agents = _sql_agent()
    store = FakeScheduledTaskStore(
        rows={
            "task_1": _task(
                prompt=_workflow_prompt(workflow.id),
                user_id="bob@example.com",
                agent_id=next(iter(agents.agents)),
                host_id=_SQL_HOST_ID,
            )
        }
    )
    plans_at_launch: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        plans_at_launch.append(journal.current_workflow_run(conv.id))

    deps = _deps(
        store,
        agent_store=agents,
        conversation_store=conversations,
        host_registry=FakeHostRegistry({_SQL_HOST_ID}),
        permission_store=permissions,
        app_state=_workflows_on(),
    )
    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()
    assert permissions.revoke_for_workflow("bob@example.com", workflow.id)
    await build_run_now(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()

    # Bob ran Alice's shared workflow until she stopped sharing it.
    shared_run, unshared_run = store.runs
    assert shared_run["status"] == "running"
    (plan,) = plans_at_launch
    assert plan.workflow_id == workflow.id
    assert (unshared_run["status"], unshared_run.get("error_code")) == (
        "failed",
        "workflow_missing",
    )
    assert {"id": "task_1", "state": "paused"} in store.updates


@pytest.mark.asyncio
async def test_an_automation_saved_continuing_a_session_runs_its_workflow_prompt_as_before(
    db_uri: str,
) -> None:
    """Its replacement session starts without the workflow, even one since deleted."""
    conversations = SqlAlchemyConversationStore(db_uri)
    workflows = open_workflow_store(conversations)
    assert workflows is not None
    workflow = workflows.create(
        user_id=None, name="Triage", description="Triage the queue", steps=_WORKFLOW_STEPS
    )
    assert workflows.delete(workflow.id, user_id=None)
    agents = _sql_agent()
    # The session it continued was deleted, so this run replaces it.
    deleted_session = uuid.uuid4().hex
    store = FakeScheduledTaskStore(
        rows={
            "task_1": _task(
                prompt=_workflow_prompt(workflow.id),
                agent_id=next(iter(agents.agents)),
                host_id=_SQL_HOST_ID,
                session_mode="continue",
                session_id=deleted_session,
            )
        }
    )
    launched: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        launched.append(conv)

    deps = _deps(
        store,
        agent_store=agents,
        conversation_store=conversations,
        host_registry=FakeHostRegistry({_SQL_HOST_ID}),
        app_state=_workflows_on(),
    )
    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()

    (run,) = store.runs
    (session,) = launched
    assert (run["status"], run.get("error_code")) == ("running", None)
    assert session.id != deleted_session
    assert open_journal_store(conversations).current_workflow_run(session.id) is None
    assert not [update for update in store.updates if update.get("state") == "paused"]


@pytest.mark.asyncio
async def test_a_run_copied_from_its_source_session_starts_as_a_run_of_the_workflow(
    db_uri: str,
) -> None:
    from omnigent.entities import MessageData, NewConversationItem

    conversations = SqlAlchemyConversationStore(db_uri)
    workflow = open_workflow_store(conversations).create(
        user_id=None, name="Triage", description="Triage the queue", steps=_WORKFLOW_STEPS
    )
    agents = _sql_agent()
    agent_id = next(iter(agents.agents))
    source = conversations.create_conversation(
        agent_id=agent_id, host_id=_SQL_HOST_ID, workspace="/repo"
    )
    conversations.append(
        source.id,
        [
            NewConversationItem(
                type="message",
                response_id="resp_1",
                data=MessageData(role=role, content=[{"type": part, "text": text}], agent=agent),
            )
            for role, part, text, agent in (
                ("user", "input_text", "triage the queue", None),
                ("assistant", "output_text", "two new issues", "claude-sdk"),
            )
        ],
    )
    store = FakeScheduledTaskStore(
        rows={
            "task_1": _task(
                prompt=_workflow_prompt(workflow.id),
                agent_id=agent_id,
                host_id=_SQL_HOST_ID,
                source_session_id=source.id,
            )
        }
    )
    journal = open_journal_store(conversations)
    assert journal is not None
    plans_at_launch: list[Any] = []

    async def _launch(conv: Any, task: Any) -> None:
        plans_at_launch.append(journal.current_workflow_run(conv.id))

    deps = _deps(
        store,
        agent_store=agents,
        conversation_store=conversations,
        host_registry=FakeHostRegistry({_SQL_HOST_ID}),
        app_state=_workflows_on(),
    )
    await build_on_fire(deps, launch_dispatch=_launch)(0, "task_1")
    await _drain()

    (run,) = store.runs
    (plan,) = plans_at_launch
    assert run["status"] == "running"
    # The run's own copy, not the source, starts as the workflow run.
    assert plan.conversation_id != source.id
    copy = conversations.get_conversation(plan.conversation_id)
    assert copy is not None and copy.labels[FORK_SOURCE_LABEL_KEY] == source.id
    assert (plan.workflow_id, plan.scheduled_task_run_id) == (workflow.id, run["run_id"])
    assert plan.content["steps"] == workflow.steps
    assert journal.current_workflow_run(source.id) is None


def test_a_run_on_another_agent_leaves_off_the_copys_mcp_picks() -> None:
    labels = {"omnigent.mcp_service.jira": "1", "omnigent.ui": "terminal"}

    same_agent = run_copy_dropped_label_keys(labels, agent_changed=False)
    other_agent = run_copy_dropped_label_keys(labels, agent_changed=True)

    # Presentation is always re-stamped for the run's agent, and the copy's permission
    # labels never describe the run, which launches with the task's mode.
    assert {
        "omnigent.ui",
        "omnigent.wrapper",
        "omnigent.claude_native.permission_mode",
        "omnigent.codex_native.approval_mode",
    } <= same_agent
    assert "omnigent.mcp_service.jira" not in same_agent
    assert "omnigent.mcp_service.jira" in other_agent


def _busy_until_check(
    live_status: str | None,
    last_scheduled_at: int | None,
    *,
    updated_at: int = 0,
    fired_at: int | None = None,
    status: str = "succeeded",
    pending: int | None = None,
):
    """The busy check over one session's persisted status and the task's latest run."""
    session_id = "sess_busy_check"
    activity = (
        {}
        if live_status is None
        else {
            session_id: SessionActivity(
                updated_at,
                live_status=live_status,
                pending_elicitation_count=pending,
                runner_id="runner_busy_check",
            )
        }
    )
    runs = (
        []
        if last_scheduled_at is None
        else [Mock(scheduled_at=last_scheduled_at, fired_at=fired_at, status=status)]
    )
    sched_store = Mock(list_runs=Mock(return_value=(runs, None)))
    conversation_store = Mock(get_session_activity=Mock(return_value=activity))
    check = build_busy_until(_deps(sched_store, conversation_store=conversation_store))
    # The scheduler passes the trigger's poll delay; these cases use its default.
    return lambda task, now: check(task, now, TRIGGER_POLL_SECONDS)


@pytest.mark.parametrize(
    ("session_mode", "live_status", "minutes_since_last_run", "wait_seconds"),
    [
        pytest.param("continue", "running", 2, TRIGGER_POLL_SECONDS, id="turn-in-progress"),
        # Never later than ten minutes after the latest poll.
        pytest.param("continue", "waiting", 9, 60, id="waiting-on-approval-until-backstop"),
        pytest.param(
            "continue", "running", BUSY_SKIP_MAX_SECONDS // 60, None, id="ten-minute-backstop"
        ),
        pytest.param("continue", "idle", 2, None, id="idle"),
        pytest.param("continue", None, 2, None, id="session-gone"),
        pytest.param("continue", "running", None, None, id="no-earlier-run"),
        pytest.param("new", "running", 2, None, id="new-session-each-run"),
    ],
)
async def test_a_busy_session_is_checked_again_later(
    session_mode, live_status, minutes_since_last_run, wait_seconds
) -> None:
    due = 1_800_003_600
    last = None if minutes_since_last_run is None else due - minutes_since_last_run * 60
    check = _busy_until_check(live_status, last)
    task = _task(
        session_mode=session_mode,
        session_id="sess_busy_check" if session_mode == "continue" else None,
        next_run_at=due,
    )
    assert await check(task, due) == (None if wait_seconds is None else due + wait_seconds)


@pytest.mark.parametrize(
    ("session_mode", "live_status", "pending", "busy"),
    [
        pytest.param("new", "running", None, False, id="new-session-each-run"),
        pytest.param("continue", "running", None, True, id="turn-in-progress"),
        pytest.param("continue", "idle", 1, True, id="waiting-on-approval"),
        pytest.param("continue", "idle", 0, False, id="idle"),
        pytest.param("continue", None, None, False, id="session-gone"),
    ],
)
async def test_a_continued_session_is_busy_while_it_works_or_waits_on_its_owner(
    session_mode, live_status, pending, busy
) -> None:
    now = 1_800_003_600
    session_id = "sess_overlap_check"
    activity = (
        {}
        if live_status is None
        else {
            session_id: SessionActivity(
                now - 60,
                live_status=live_status,
                pending_elicitation_count=pending,
                runner_id="runner_overlap_check",
            )
        }
    )
    conversation_store = Mock(get_session_activity=Mock(return_value=activity))
    check = build_session_busy(_deps(Mock(), conversation_store=conversation_store))
    task = _task(
        session_mode=session_mode,
        session_id=session_id if session_mode == "continue" else None,
        next_run_at=now,
    )
    assert await check(task) is busy


@pytest.mark.parametrize(
    ("live_status", "pending", "blocked_on", "runner_seen_ago", "awaits"),
    [
        pytest.param("running", None, None, 10, False, id="turn-in-progress"),
        pytest.param("idle", 1, None, 10, True, id="waiting-on-approval"),
        # A terminal prompt with no web card shows as a running session parked on it.
        pytest.param("running", 0, "permission prompt", 10, True, id="waiting-on-terminal-prompt"),
        # An OpenCode provider retry parks nothing on a person: its turn is still working.
        pytest.param(
            "running", 0, "Retrying (attempt 2): 429 slow down", 10, False, id="provider-retry"
        ),
        # A dead runner's prompts died with it; the occurrence goes on to reconnect it.
        pytest.param("idle", 1, None, RUNNER_LIVENESS_TTL_S + 60, False, id="runner-gone"),
        pytest.param("running", 0, "permission prompt", None, False, id="runner-never-seen"),
        pytest.param("idle", 0, None, 10, False, id="idle"),
        pytest.param(None, None, None, 10, False, id="session-gone"),
    ],
)
async def test_a_continued_session_awaits_an_answer_only_while_an_approval_or_question_waits(
    live_status, pending, blocked_on, runner_seen_ago, awaits
) -> None:
    now = int(time.time())
    session_id = "sess_awaits_check"
    activity = (
        {}
        if live_status is None
        else {
            session_id: SessionActivity(
                now - 60,
                live_status=live_status,
                pending_elicitation_count=pending,
                runner_id="runner_awaits_check",
                blocked_on=blocked_on,
                runner_last_seen=None if runner_seen_ago is None else now - runner_seen_ago,
            )
        }
    )
    conversation_store = Mock(get_session_activity=Mock(return_value=activity))
    check = build_session_awaits_answer(_deps(Mock(), conversation_store=conversation_store))
    task = _task(session_mode="continue", session_id=session_id, next_run_at=now)
    assert await check(task) is awaits


async def test_a_trigger_without_a_session_yet_polls_now() -> None:
    due = 1_800_003_600
    check = _busy_until_check("running", due - 60)
    task = _task(session_mode="continue", session_id=None, next_run_at=due)
    assert await check(task, due) is None


async def test_a_late_poll_counts_the_ten_minutes_from_the_current_time() -> None:
    due = 1_800_003_600
    # A Run now went out five minutes before this poll was due.
    check = _busy_until_check("running", due - 5 * 60)
    task = _task(session_mode="continue", session_id="sess_busy_check", next_run_at=due)
    assert await check(task, due) == due + TRIGGER_POLL_SECONDS
    # Dispatched half an hour late, the poll is sent even though the session looks busy.
    assert await check(task, due + 30 * 60) is None


async def test_the_ten_minutes_count_from_when_the_latest_poll_went_out() -> None:
    due = 1_800_003_600
    # The latest poll was due half an hour ago but only went out two minutes ago.
    check = _busy_until_check("running", due - 30 * 60, fired_at=due - 2 * 60)
    task = _task(session_mode="continue", session_id="sess_busy_check", next_run_at=due)
    assert await check(task, due) == due + TRIGGER_POLL_SECONDS


async def test_the_ten_minutes_count_from_the_tasks_latest_firing() -> None:
    due = 1_800_003_600
    # The newest run by schedule went out nine minutes ago, but a later firing two
    # minutes ago is the task's last run.
    check = _busy_until_check("running", due - 9 * 60, fired_at=due - 9 * 60)
    task = _task(
        session_mode="continue",
        session_id="sess_busy_check",
        next_run_at=due,
        last_run_at=due - 2 * 60,
    )
    assert await check(task, due) == due + TRIGGER_POLL_SECONDS


@pytest.mark.parametrize("status", ["scheduled", "starting"])
async def test_a_poll_still_being_delivered_counts_as_busy(status) -> None:
    due = 1_800_003_600
    # The session looks quiet, but the previous poll is still on its way, e.g. in a sandbox.
    check = _busy_until_check("idle", due - 60, fired_at=due - 60, status=status)
    task = _task(session_mode="continue", session_id="sess_busy_check", next_run_at=due)
    assert await check(task, due) == due + TRIGGER_POLL_SECONDS


@pytest.mark.parametrize(
    ("pending", "wait_seconds"),
    [
        pytest.param(1, TRIGGER_POLL_SECONDS, id="approval-pending"),
        pytest.param(0, None, id="nothing-pending"),
    ],
)
async def test_an_idle_native_session_waiting_on_an_approval_counts_as_busy(
    pending, wait_seconds
) -> None:
    due = 1_800_003_600
    # Quiet for three minutes, and the previous poll went out five minutes ago.
    check = _busy_until_check("idle", due - 300, updated_at=due - 180, pending=pending)
    task = _task(session_mode="continue", session_id="sess_busy_check", next_run_at=due)
    assert await check(task, due) == (None if wait_seconds is None else due + wait_seconds)


async def test_the_backstop_caps_the_quiet_wait() -> None:
    due = 1_800_003_600
    # Quiet for only 10 seconds, but the latest poll went out 9.5 minutes ago.
    check = _busy_until_check("idle", due - 570, updated_at=due - 10)
    task = _task(session_mode="continue", session_id="sess_busy_check", next_run_at=due)
    assert await check(task, due) == due + 30


@pytest.mark.parametrize(
    ("seconds_since_change", "wait_seconds"),
    [
        pytest.param(30, BUSY_QUIET_SECONDS - 30, id="pausing-between-steps"),
        pytest.param(BUSY_QUIET_SECONDS, None, id="quiet-for-two-minutes"),
    ],
)
async def test_an_idle_session_is_polled_two_quiet_minutes_after_its_last_change(
    seconds_since_change, wait_seconds
) -> None:
    due = 1_800_003_600
    check = _busy_until_check("idle", due - 5 * 60, updated_at=due - seconds_since_change)
    task = _task(session_mode="continue", session_id="sess_busy_check", next_run_at=due)
    assert await check(task, due) == (None if wait_seconds is None else due + wait_seconds)


def test_a_loop_timer_fires_its_prompt_as_a_tagged_message() -> None:
    """A /loop tick is the prompt itself, labelled for the transcript; an agent's stays hidden."""
    loop = _task(
        kind="timer", name="Loop: check CI", prompt="check CI", rrule="FREQ=SECONDLY;INTERVAL=300"
    )
    assert fire_mod._task_event(loop).data == {
        "role": "user",
        "origin": "loop",
        "content": [{"type": "input_text", "text": "check CI"}],
    }
    wake = "[System: timer task_1 fired]\nnote: 'check CI'"
    agent = _task(
        kind="timer", name="Timer: check CI", prompt=wake, rrule="FREQ=SECONDLY;INTERVAL=300"
    )
    assert fire_mod._task_event(agent).data == {
        "role": "user",
        "is_meta": True,
        "content": [{"type": "input_text", "text": wake}],
    }


async def test_continuation_interprets_profile_arguments_for_the_sessions_harness(
    db_uri: str,
) -> None:
    from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore

    conversations = SqlAlchemyConversationStore(db_uri)
    task = _task(agent_id="a" * 32, permission_mode="auto", host_id=None, workspace=None)
    for harness, expected_code in (
        ("claude-native", None),
        ("codex-native", fire_mod.UNATTENDED_PERMISSION_ERROR_CODE),
    ):
        session = conversations.create_conversation(
            agent_id=task.agent_id,
            harness_override=harness,
            terminal_launch_args=["-p", "hi"],
        )
        saved = conversations.get_conversation(session.id)
        problem = fire_mod.check_continued_session(
            task, saved, host_store=None, permission_store=None
        )
        assert (problem[1] if problem else None) == expected_code


@pytest.mark.parametrize(
    ("task_owner", "host_owner", "host_generation", "expected"),
    [
        ("owner", "owner", "generation", True),
        ("owner", "other", "generation", False),
        ("owner", "owner", "old-generation", False),
        (None, "other", None, True),
    ],
)
def test_sandbox_host_ownership_uses_the_current_account(
    task_owner: str | None, host_owner: str, host_generation: str | None, expected: bool
) -> None:
    task = _sandbox_continue_task(user_id=task_owner, account_generation="generation")
    host = _FakeHost("host", host_owner, account_generation=host_generation)
    assert fire_mod._task_owns_host(task, host) is expected


@pytest.mark.asyncio
@pytest.mark.parametrize("host_case", ["owner", "other", "old-generation", "missing", "error"])
async def test_sandbox_continue_validates_the_registered_host(host_case: str) -> None:
    task = _sandbox_continue_task(user_id="owner", account_generation="generation")
    host_id = continued_sandbox_host_id(task.id, task.workspace_id)
    host = _FakeHost(
        host_id,
        "other" if host_case == "other" else "owner",
        account_generation="old-generation" if host_case == "old-generation" else "generation",
        sandbox_provider="box",
    )
    hosts = FakeHostStore({} if host_case == "missing" else {host_id: host})
    if host_case == "error":
        hosts.get_host = Mock(side_effect=RuntimeError("store unavailable"))
    deps = _deps(FakeScheduledTaskStore(), host_store=hosts, sandbox_config=_FakeSandboxConfig())
    if host_case in ("owner", "missing"):
        assert (await fire_mod._resolve_effective_task(deps, task)).host_id is None
    else:
        with pytest.raises(fire_mod._CannotLaunchScheduledFire) as raised:
            await fire_mod._resolve_effective_task(deps, task)
        assert raised.value.error_code == (
            "host_store_failed" if host_case == "error" else "host_not_owned"
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_matches", [True, False])
async def test_sandbox_continuation_binding_checks_the_host_owner(owner_matches: bool) -> None:
    task = _sandbox_continue_task(
        user_id="owner", account_generation="generation", last_run_conversation_id="conv_prev"
    )
    host_id = continued_sandbox_host_id(task.id, task.workspace_id)
    host = _FakeHost(
        host_id,
        "owner" if owner_matches else "other",
        account_generation="generation",
        sandbox_provider="box",
    )
    conv = _continued_session(host_id=host_id, workspace="/ws")
    hosts = FakeHostStore({host_id: host})
    deps = _deps(
        FakeScheduledTaskStore(),
        host_store=hosts,
        conversation_store=_ExistingConversationStore(conv),
    )
    assert await fire_mod._continued_host_binding(deps, task) == (
        (host_id, "/ws") if owner_matches else None
    )
    problem = fire_mod.continued_session_placement_problem(task, conv, host_store=hosts)
    assert (problem[1] if problem else None) == (None if owner_matches else "host_not_owned")


@pytest.mark.parametrize(
    ("owner_team", "host_user", "problem"),
    [
        ("team-a", "principal", None),
        ("team-a", "owner", "continued_session_incompatible"),
        (None, "owner", "continued_session_incompatible"),
    ],
    ids=["team_box", "team_task_owners_sandbox", "personal_task_sandbox"],
)
def test_a_team_task_continues_on_its_sandbox_marked_team_host(
    owner_team: str | None, host_user: str, problem: str | None
) -> None:
    """A team's box may be marked as a sandbox, but it's the team task's lasting host. The
    owner's own sandbox is never a connected-host task's, team or not."""
    task = _task(user_id="owner", account_generation="generation", owner_team=owner_team)
    generation = "generation" if host_user == "owner" else None
    host = _FakeHost("host_1", host_user, account_generation=generation, sandbox_provider="box")
    found = fire_mod.continued_session_placement_problem(
        task, _continued_session(), host_store=FakeHostStore({"host_1": host})
    )
    assert (found[1] if found else None) == problem


@pytest.mark.asyncio
@pytest.mark.parametrize("host_case", ["owner", "other", "old-generation", "missing", "error"])
async def test_sandbox_reuse_checks_ownership_before_waking(
    monkeypatch: pytest.MonkeyPatch, host_case: str
) -> None:
    from omnigent.server.routes import sessions

    task = _sandbox_continue_task(user_id="owner", account_generation="generation")
    host_id = continued_sandbox_host_id(task.id, task.workspace_id)
    conv = _continued_session(host_id=host_id)
    host = _FakeHost(
        host_id,
        "other" if host_case == "other" else "owner",
        account_generation="old-generation" if host_case == "old-generation" else "generation",
        sandbox_provider="box",
    )
    hosts = FakeHostStore({} if host_case == "missing" else {host_id: host})
    if host_case == "error":
        hosts.get_host = Mock(side_effect=RuntimeError("store unavailable"))
    wake = AsyncMock(return_value=(object(), conv))
    send = AsyncMock()
    monkeypatch.setattr(sessions, "ensure_runner_connected", wake)
    monkeypatch.setattr(fire_mod, "_send_prompt", send)
    dispatch = fire_mod._make_reuse_dispatch(_deps(FakeScheduledTaskStore(), host_store=hosts))
    if host_case == "owner":
        await dispatch(conv, task)
        wake.assert_awaited_once()
        send.assert_awaited_once()
    else:
        with pytest.raises(fire_mod._CannotLaunchScheduledFire) as raised:
            await dispatch(conv, task)
        expected = {"missing": "host_not_found", "error": "host_store_failed"}.get(
            host_case, "host_not_owned"
        )
        assert raised.value.error_code == expected
        assert fire_mod._launch_failure(raised.value)["error_code"] == expected
        wake.assert_not_awaited()
        send.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("host_case", ["owner", "other", "old-generation"])
async def test_sandbox_start_checks_ownership_before_launching(
    monkeypatch: pytest.MonkeyPatch, host_case: str
) -> None:
    from omnigent.factory import slack_manager_fire
    from omnigent.server.managed_hosts import ManagedLaunchTracker
    from omnigent.server.routes import sessions

    task = _sandbox_continue_task(user_id="owner", account_generation="generation")
    host_id = continued_sandbox_host_id(task.id, task.workspace_id)
    host = _FakeHost(
        host_id,
        "other" if host_case == "other" else "owner",
        account_generation="old-generation" if host_case == "old-generation" else "generation",
        sandbox_provider="box",
    )
    tracker = ManagedLaunchTracker()

    async def launch(**kwargs: Any) -> None:
        kwargs["tracker"].finish(kwargs["session_id"])

    run_launch = AsyncMock(side_effect=launch)
    fail_run = AsyncMock()
    clear_marker = AsyncMock()
    monkeypatch.setattr(sessions, "_run_managed_launch", run_launch)
    monkeypatch.setattr(sessions, "_publish_sandbox_status", Mock())
    monkeypatch.setattr(
        sessions,
        "_start_managed_launch_task",
        lambda _session_id, coro, **_kwargs: asyncio.create_task(coro),
    )
    monkeypatch.setattr(fire_mod, "_end_failed_first_start", fail_run)
    monkeypatch.setattr(slack_manager_fire, "clear_manager_initializing", clear_marker)
    deps = _deps(
        FakeScheduledTaskStore(),
        host_store=FakeHostStore({host_id: host}),
        sandbox_config=_FakeSandboxConfig(),
        managed_launches=tracker,
    )
    start = fire_mod._make_managed_sandbox_start(deps)
    launch_task = start(
        _continued_session(),
        task,
        host_id,
        fire_mod._LaunchErrorCodes(before_binding="before", after_binding="after"),
    )
    if host_case == "owner":
        await launch_task
        run_launch.assert_awaited_once()
        assert run_launch.await_args.kwargs["relaunch_host"] is host
        fail_run.assert_not_awaited()
    else:
        with pytest.raises(fire_mod._CannotLaunchScheduledFire):
            await launch_task
        run_launch.assert_not_awaited()
        assert fail_run.await_args.args[4] == "host_not_owned"
        assert tracker.get("conv_prev").settled.is_set()
    clear_marker.assert_not_awaited()


@pytest.mark.asyncio
async def test_sandbox_host_store_failure_records_a_failed_fire() -> None:
    task = _sandbox_continue_task()
    hosts = FakeHostStore()
    hosts.get_host = Mock(side_effect=RuntimeError("store unavailable"))
    store = FakeScheduledTaskStore(rows={task.id: task})
    conversations = FakeConversationStore()
    deps = _deps(
        store,
        host_store=hosts,
        conversation_store=conversations,
        sandbox_config=_FakeSandboxConfig(),
    )
    await build_on_fire(deps)(0, task.id)
    await _drain()
    assert [run["error_code"] for run in store.runs] == ["host_store_failed"]
    assert conversations.created == []


@pytest.mark.asyncio
async def test_sandbox_join_refusal_records_its_code() -> None:
    task = _sandbox_continue_task(last_run_conversation_id="conv_prev")
    host_id = continued_sandbox_host_id(task.id, task.workspace_id)
    host = _FakeHost(host_id, "local", sandbox_provider="box")
    conv = _continued_session(host_id=host_id, workspace="/ws")
    store = FakeScheduledTaskStore(rows={task.id: task})
    deps = _deps(
        store,
        host_store=FakeHostStore({host_id: host}),
        conversation_store=_ExistingConversationStore(conv),
        sandbox_config=_FakeSandboxConfig(),
    )

    async def refuse(_conv: Any, _task: Any) -> None:
        raise fire_mod._CannotLaunchScheduledFire("host not owned", error_code="host_not_owned")

    await build_on_fire(deps, launch_dispatch=refuse)(0, task.id)
    await _drain()
    assert [run["error_code"] for run in store.runs] == ["host_not_owned"]


@pytest.mark.asyncio
async def test_missing_sandbox_host_keeps_the_existing_session_binding(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from omnigent.server.routes import sessions

    task = _sandbox_continue_task(session_id="conv_prev")
    host_id = continued_sandbox_host_id(task.id, task.workspace_id)
    store = FakeScheduledTaskStore(rows={task.id: task})
    conversations = _ExistingConversationStore(
        _continued_session(host_id=host_id, workspace="/ws")
    )
    wake = AsyncMock()
    monkeypatch.setattr(sessions, "ensure_runner_connected", wake)
    deps = _deps(
        store,
        conversation_store=conversations,
        host_store=FakeHostStore(),
        sandbox_config=_FakeSandboxConfig(),
    )
    await build_on_fire(deps)(0, task.id)
    await _drain()
    assert [run["error_code"] for run in store.runs] == ["host_not_found"]
    assert store.released == []
    wake.assert_not_awaited()


@pytest.mark.parametrize(
    ("harness", "expected"), [("genie", "full-access"), ("codex-native", None), (None, None)]
)
def test_a_harness_the_caller_resolved_is_not_read_again(
    monkeypatch: pytest.MonkeyPatch, harness: str | None, expected: str | None
) -> None:
    """An unflagged session's mode depends on its harness; a caller that has it skips the read."""
    agent_store = Mock()
    agent_store.get.side_effect = AssertionError("the session's agent was read again")
    monkeypatch.setattr("omnigent.runtime._globals._agent_store", agent_store)
    conv = _FakeConversation(id="conv-1", agent_id="ag_1", terminal_launch_args=None)

    assert fire_mod.session_approval_skipping_mode(conv, harness=harness) == expected
    agent_store.get.assert_not_called()


@pytest.mark.parametrize(
    ("launch_args", "harness_override", "refused"),
    [
        # An unflagged Genie session runs with full access, so an asking automation is refused.
        (None, "genie", True),
        (["--genie-permission-mode", "full-access"], "genie", True),
        # Genie's flag names Genie even when the session's harness can't be resolved.
        (["--genie-permission-mode", "full-access"], None, True),
        (
            [
                "--genie-permission-mode",
                "full-access",
                "--genie-permission-mode",
                "approve-for-me",
            ],
            "genie",
            False,
        ),
        (["--genie-permission-mode", "ask-for-approval"], "genie", False),
    ],
)
def test_an_asking_automation_refuses_a_genie_session_that_runs_with_full_access(
    launch_args: list[str] | None, harness_override: str | None, refused: bool
) -> None:
    task = _task(permission_mode="ask-for-approval")
    # Where the automation pins it, so only the mode can refuse it.
    conv = _FakeConversation(
        id="conv-genie",
        agent_id="ag_1",
        terminal_launch_args=launch_args,
        harness_override=harness_override,
        host_id=task.host_id,
        workspace=task.workspace,
    )

    problem = fire_mod.check_continued_session(task, conv, host_store=None, permission_store=None)

    if refused:
        assert problem is not None and problem[1] == "permission_mode_not_allowed"
    else:
        assert problem is None

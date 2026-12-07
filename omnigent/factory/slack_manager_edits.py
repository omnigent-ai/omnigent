"""Factory-only scheduled-task edit preparation and rollback privacy policy."""

from __future__ import annotations

import asyncio
from collections.abc import Collection
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any

from omnigent.errors import ErrorCode, OmnigentError, WrongReplicaError
from omnigent.factory.project_settings import factory_settings
from omnigent.factory.slack_trigger import (
    PreparedManagerSession,
    factory_target,
    manager_workspace_fields,
)
from omnigent.inner._subprocess_lifecycle import await_cleanup_task
from omnigent.server.auth import RESERVED_USER_LOCAL

if TYPE_CHECKING:
    from fastapi import Request

    from omnigent.entities import ScheduledTask
    from omnigent.factory.runtime import FactoryRuntime


@dataclass
class ManagerTaskEdit:
    """Keep preparation and cancellation out of ordinary scheduled-task updates."""

    factory: FactoryRuntime | None
    existing: ScheduledTask
    enabled: bool
    prepared: PreparedManagerSession | None = None

    def guard(self, current: ScheduledTask) -> None:
        if self.prepared is not None:
            self.prepared.guard(current)

    async def discard(self) -> None:
        if self.prepared is not None:
            assert self.factory is not None
            await await_cleanup_task(
                asyncio.create_task(self.factory.slack_manager_executor.run(self.prepared.discard))
            )

    async def prepare(self, fields: dict[str, Any]) -> None:
        existing = self.existing
        prompt = fields["prompt"] if fields.get("prompt") is not None else existing.prompt
        if factory_target(prompt) is None:
            return
        loses_session = fields.get("session_id", existing.session_id) is None and (
            "session_id" in fields or fields.get("state") == "active"
        )
        if loses_session and self.enabled:
            if fields.get("session_mode", existing.session_mode) != "continue":
                raise OmnigentError(
                    "Slack managers must continue a private session", code=ErrorCode.CONFLICT
                )
            assert self.factory is not None
            prepare_reset = self.factory.slack_manager_prepare_reset
            if prepare_reset is None:
                raise OmnigentError(
                    "Slack manager preparation is unavailable", code=ErrorCode.CONFLICT
                )
            executor = self.factory.slack_manager_executor
            preparation = asyncio.ensure_future(
                executor.run(
                    prepare_reset,
                    existing,
                    replace(
                        existing,
                        **{k: v for k, v in fields.items() if k != "prompt"},
                        prompt=prompt,
                    ),
                )
            )
            try:
                self.prepared = await asyncio.shield(preparation)
            except asyncio.CancelledError:
                await await_cleanup_task(preparation)
                prepared = preparation.result()
                if prepared is not None:
                    await await_cleanup_task(asyncio.create_task(executor.run(prepared.discard)))
                raise
            if self.prepared is not None:
                fields["session_id"] = self.prepared.session_id
                fields["host_id"] = self.prepared.host_id
            else:
                # A beta outage cannot block a core edit or enable an unverified poller.
                fields["session_id"] = None
                fields["state"] = "paused"
        if (
            not self.enabled
            and (fields.get("state") or existing.state) != "deleted"
            and fields.get("session_id", existing.session_id) is None
        ):
            fields["state"] = "paused"


async def begin_manager_edit(
    request: Request,
    existing: ScheduledTask,
    fields: dict[str, Any],
    explicit_fields: set[str],
    session_bound_fields: Collection[str],
) -> ManagerTaskEdit | None:
    """Unmarked edits return without stores; execution also requires project opt-in."""
    prompt = fields["prompt"] if fields.get("prompt") is not None else existing.prompt
    target = factory_target(prompt)
    if target is None:
        return None
    factory = getattr(request.app.state, "factory", None)
    enabled = False
    if factory is not None and factory.may_be_enabled() and factory.enabled_for(existing.user_id):
        project = await asyncio.to_thread(factory.project, target[0], refresh_gate=False)
        enabled = (
            project is not None
            and (project.user_id or RESERVED_USER_LOCAL)
            == (existing.user_id or RESERVED_USER_LOCAL)
            and factory_settings(project.config).get("enabled") is True
        )
    edit = ManagerTaskEdit(factory, existing, enabled)
    if not enabled:
        return edit
    assert factory is not None
    resets = (
        ("session_id" in fields and fields["session_id"] is None)
        or (fields.get("state") == "active" and existing.session_id is None)
        or fields.get("session_mode") == "new"
        or any(
            name in fields and fields[name] != getattr(existing, name)
            for name in session_bound_fields
        )
    )
    if fields.get("state") == "active" and not resets:
        resume_problem = factory.slack_manager_resume_problem
        if resume_problem is None:
            raise OmnigentError(
                "Slack manager preparation is unavailable", code=ErrorCode.CONFLICT
            )
        problem = await asyncio.to_thread(resume_problem, existing, target)
        if problem is not None:
            raise OmnigentError(problem, code=ErrorCode.CONFLICT)
    if "host_id" in explicit_fields and fields.get("host_id") is not None:
        from omnigent.db.account_authority import account_generation
        from omnigent.server.routes._host_launch import resolve_host_owner

        host_store = getattr(request.app.state, "host_store", None)
        if host_store is not None:
            host = await asyncio.to_thread(
                resolve_host_owner,
                user_id=existing.user_id,
                host_id=fields["host_id"],
                host_store=host_store,
            )
            if existing.user_id is not None and host.account_generation != account_generation(
                existing.user_id
            ):
                raise OmnigentError(
                    "The host's account registration was revoked", code=ErrorCode.FORBIDDEN
                )
            if host.sandbox_provider is not None:
                raise OmnigentError(
                    "automations cannot use an existing sandbox; "
                    "select a new sandbox for each run",
                    code=ErrorCode.INVALID_INPUT,
                )
    if resets:
        check_host = factory.slack_manager_check_host
        if check_host is None:
            raise OmnigentError(
                "Slack manager preparation is unavailable", code=ErrorCode.CONFLICT
            )
        try:
            placement = await check_host(
                existing.user_id,
                fields.get("host_id", existing.host_id),
                target[0],
                fields.get("execution_target", existing.execution_target),
            )
        except WrongReplicaError as error:
            error.replay_safe = True
            raise
        if placement is None:
            raise OmnigentError("Start the Lead, then retry this edit", code=ErrorCode.CONFLICT)
        if placement.host_id != existing.host_id:
            for name, value in manager_workspace_fields(existing, discard_routing=True).items():
                fields.setdefault(name, value)
        fields["host_id"] = placement.host_id
        fields["execution_target"] = placement.execution_target
    return edit

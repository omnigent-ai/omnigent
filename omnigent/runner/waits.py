"""Runner-local waits. Only transitions, expiry and repeated read failures wake the model."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import datetime
from functools import partial
from pathlib import Path
from typing import Any

import httpx

from omnigent.runner import watch
from omnigent.runner.github_resource import PR_READ_FAILED_REASONS, PR_READ_NO_ANSWER_REASONS
from omnigent.runner.journal_tools import server_waits_enabled
from omnigent.runner.pr_resource import read_pull_request
from omnigent.runner.session_prs import PullRequestRef
from omnigent.runner.subagent_work import WakeOutcome
from omnigent.tools.builtins.scheduled_tasks import canonical_scheduled_task_id
from omnigent.tools.builtins.wait import TERMINAL_EVENTS, WaitConfig, validate_wait_set_args
from omnigent.tools.builtins.watch import DEFAULT_MAX_CONSECUTIVE_ERRORS, MAX_WATCH_NOTE_CHARS

_logger = logging.getLogger(__name__)
_sleep = asyncio.sleep
_monotonic = time.monotonic
_COUNT_FIELDS = ("total", "failing", "pending", "passing", "cancelled", "skipped")


@dataclass
class Observation:
    state: dict[str, Any]
    supported: set[str] = field(default_factory=set)
    held: dict[str, Any] = field(default_factory=dict)
    green: tuple[str, int] | None = None


def observe_pull_request(pr: dict[str, Any], previous: Observation | None = None) -> Observation:
    status = pr.get("state")
    head = pr.get("head_sha") or ""
    result = Observation(
        {"state": status if status in ("OPEN", "MERGED", "CLOSED") else "UNKNOWN"}
    )
    if isinstance(head, str) and re.fullmatch(r"[a-fA-F0-9]{1,64}", head):
        result.state["head"] = head
    if status in ("MERGED", "CLOSED"):
        result.held[status.lower()] = True
    checks = pr.get("checks")
    if isinstance(checks, dict) and pr.get("checks_supported") is not False:
        counts = {k: checks.get(k, 0) for k in _COUNT_FIELDS}
        if not all(type(n) is int and n >= 0 for n in counts.values()):
            raise ValueError("invalid check counts")
        result.state["checks"] = counts
        if "failing" in checks or {"pending", "cancelled"} <= checks.keys():
            result.supported.add("checks_failed")
        if head and {"failing", "pending", "total"} <= checks.keys():
            result.supported.add("checks_passed")
        if counts["failing"] or (checks.get("pending") == 0 and counts["cancelled"]):
            result.held["checks_failed"] = head
        elif (
            "checks_passed" in result.supported
            and head
            and counts["total"]
            and not counts["pending"]
            and not checks.get("partial")
        ):
            result.green = (head, counts["total"])
            if previous and (
                result.green == previous.green or previous.held.get("checks_passed") == head
            ):
                result.held["checks_passed"] = head
    reviewers = pr.get("reviewers") or []
    if "review_decision" in pr or "reviewers" in pr:
        result.supported.update(("approved", "changes_requested"))
        decisions = (
            {pr["review_decision"]}
            if pr.get("review_decision")
            else {r.get("state") for r in reviewers}
        )
        for decision in ("CHANGES_REQUESTED", "APPROVED"):
            if decision in decisions:
                result.held[decision.lower()] = True
                break
    if "merge_state_status" in pr:
        result.supported.add("conflict")
        if pr["merge_state_status"] == "DIRTY":
            result.held["conflict"] = head
    latest = previous.held.get("commented") if previous else None
    if pr.get("author") and ("comments" in pr or "reviewers" in pr):
        result.supported.add("commented")
        comments = [(c.get("author"), c.get("created_at")) for c in pr.get("comments", [])]
        comments.extend(
            (r.get("login"), r.get("submitted_at"))
            for r in reviewers
            if r.get("state") == "COMMENTED"
        )
        for author, stamp in comments:
            if author and stamp and author.casefold() != pr["author"].casefold():
                created = datetime.fromisoformat(stamp)
                if created.tzinfo and (not latest or created > latest):
                    latest = created
    if latest is not None:
        result.held["commented"] = latest
    return result


_DISABLED = "session_waits is not enabled on this server"
_RATE_LIMITED = "provider rate limited"


async def _read(
    client: httpx.AsyncClient, root: str, reference: PullRequestRef, previous: Observation | None
) -> Observation | str:
    try:
        if not await server_waits_enabled(client):
            return _DISABLED
        info = await asyncio.wait_for(
            asyncio.to_thread(read_pull_request, root, reference), timeout=30
        )
        if info.get("pr") is not None:
            return observe_pull_request(info["pr"], previous)
        reason = info.get("pr_read_reason") or info.get("reason")
        if info.get("rate_limited") or reason == "rate_limited":
            return _RATE_LIMITED
        if (
            isinstance(reason, str)
            and reason in PR_READ_FAILED_REASONS | PR_READ_NO_ANSWER_REASONS
        ):
            return reason
        return (
            "CLI unavailable"
            if info.get("gh_available") is False
            else "not signed in or pull request unavailable"
        )
    except Exception:  # A malformed provider payload must not kill the waiting task.
        _logger.warning("Pull request wait read failed", exc_info=True)
        return "failed to read pull request"


async def _follow(
    config: WaitConfig,
    current: Observation,
    deadline: float,
    read: Callable[[Observation | None], Awaitable[Observation | str]],
    wake: Callable[[str, list[str], Observation, str], Awaitable[WakeOutcome]],
) -> bool:
    """Follow the pull request; return whether the wait ended without an undelivered wake."""
    latest = current
    delay, errors = config.interval_seconds, 0
    pending: tuple[str, list[str], Observation, str] | None = None
    while True:
        await _sleep(min(delay, max(0, deadline - _monotonic())))
        if _monotonic() >= deadline:
            break
        delay = config.interval_seconds
        try:
            observed = (
                _DISABLED
                if pending and pending[1] == ["waits_disabled"]
                else await asyncio.wait_for(read(latest), deadline - _monotonic())
            )
        except TimeoutError:
            break
        if isinstance(observed, Observation):
            latest, errors = observed, 0
        elif observed == _DISABLED:
            if pending is None or pending[1] != ["waits_disabled"]:
                pending = ("failed", ["waits_disabled"], latest, uuid.uuid4().hex)
        elif observed == _RATE_LIMITED:
            delay = max(delay, 600)
        else:
            errors += 1
            if errors >= DEFAULT_MAX_CONSECUTIVE_ERRORS and not pending:
                pending = ("failed", [], latest, uuid.uuid4().hex)
        if _monotonic() >= deadline:
            break
        # Finish the same notice before advancing the baseline to a later read.
        while True:
            if not pending:
                events = [
                    e
                    for e in config.events
                    if e in latest.held and latest.held[e] != current.held.get(e)
                ]
                if not events:
                    current = latest
                    break
                pending = ("triggered", events, latest, uuid.uuid4().hex)
            outcome = await wake(*pending)
            if outcome == WakeOutcome.FAILED:
                break
            status, events, current, _ = pending
            if (
                outcome == WakeOutcome.NOT_RUN
                or status == "failed"
                or not config.repeat
                or set(events).intersection(TERMINAL_EVENTS)
            ):
                return True
            pending = None
    if await wake("expired", [], latest, uuid.uuid4().hex) != WakeOutcome.FAILED:
        return True
    _logger.error("Could not deliver expiry for wait on %s", config.pull_request.url)
    return False


async def execute_wait_set(
    args: dict[str, Any],
    *,
    server_client: httpx.AsyncClient | None,
    conversation_id: str | None,
    runner_workspace: Path | None,
    agent_spec: object,
    caller_user_id: str | None,
) -> str:
    from omnigent.runner import app
    from omnigent.runner.tool_dispatch import (
        DeferredWakeActorUnavailable,
        _deferred_wake_actor,
        _delete_server_timer,
        _save_server_timer,
        _server_saves_timers,
        deferred_wake_actor_enabled,
    )

    config = validate_wait_set_args(args)
    if isinstance(config, str):
        return json.dumps({"error": config})
    if server_client is None or conversation_id is None:
        return json.dumps({"error": "sys_wait_set requires a session and a server"})
    if watch.active_watch_count(conversation_id) >= watch.MAX_WATCHERS_PER_SESSION:
        return json.dumps(
            {"error": "session watcher limit reached; cancel one with sys_watch_cancel first"}
        )
    root = watch._resolve_watch_cwd(runner_workspace, agent_spec)
    cwd = str(root) if root and Path(root).is_dir() else os.path.abspath(os.sep)
    reference = config.pull_request
    deadline = _monotonic() + config.deadline_seconds
    watch_id = f"watch_{uuid.uuid4().hex}"

    read = partial(_read, server_client, cwd, reference)

    saved_timer_id: str | None = None

    async def clear_deadline() -> None:
        if saved_timer_id is not None:
            deleted = await _delete_server_timer(server_client, conversation_id, saved_timer_id)
            if not isinstance(deleted, dict) or "error" in deleted:
                _logger.warning(
                    "Could not cancel saved deadline %s for wait %s", saved_timer_id, watch_id
                )

    async def prepare():
        nonlocal saved_timer_id
        current = await read(None)
        if isinstance(current, str):
            return {"error": current}, None
        already = [e for e in config.events if e in current.held]
        missing = sorted(set(config.events) - current.supported - set(TERMINAL_EVENTS))
        result: dict[str, Any] = {
            "pull_request": reference.url,
            "state": current.state,
            "wake_on": config.events,
            "already": already,
            **({"not_reported": missing} if missing else {}),
        }
        if set(already).intersection(TERMINAL_EVENTS) or (
            "wake_on" in config.model_fields_set
            and not config.repeat
            and set(already) - {"commented"}
        ):
            return {
                **result,
                "status": "already_met",
                "events": [e for e in already if e != "commented"],
            }, None
        if missing and not current.supported.intersection(config.events):
            return {
                "error": "provider does not report: " + ", ".join(missing),
                "not_reported": missing,
            }, None

        attribute_wake = deferred_wake_actor_enabled()
        actor = (
            await _deferred_wake_actor(
                caller_user_id=caller_user_id,
                server_client=server_client,
                conversation_id=conversation_id,
                label_only=True,
            )
            if attribute_wake
            else None
        )

        async def wake(
            status: str, events: list[str], observed: Observation, stable_id: str
        ) -> WakeOutcome:
            state = observed.state
            lines = [
                f"pull_request={reference.url}",
                f"events={','.join(events) or 'none'}",
                f"state={state['state']}",
            ]
            if head := state.get("head"):
                lines.append(f"head={head}")
            if counts := state.get("checks"):
                lines.append("checks: " + " ".join(f"{k}={v}" for k, v in counts.items()))
            if status == "failed":
                lines.append(
                    "The server turned waits off."
                    if events
                    else "Five consecutive pull request reads failed."
                )
            lines.append("Read the pull request for details.")
            return await watch._post_watch_wake(
                server_client=server_client,
                conversation_id=conversation_id,
                watch_id=watch_id,
                event=status,
                note=config.note,
                metadata_lines=lines,
                stable_id=stable_id,
                label="wait",
                created_by=actor,
            )

        # Never persist a timer as the owner if the runner opted out of identifying the actor.
        if attribute_wake and await _server_saves_timers(server_client):
            note = (
                f"This is the backstop for the wait on {reference.url}, which ended without "
                "telling you, most likely because the runner restarted. Read the pull request "
                "and set a new wait if you still need one."
            )
            if config.note:
                note += ("\n" + config.note)[: max(0, MAX_WATCH_NOTE_CHARS - len(note))]
            saved = await _save_server_timer(
                server_client,
                conversation_id,
                max(1, deadline - _monotonic() + 300),
                False,
                note,
                created_by=actor,
            )
            if isinstance(saved, dict) and saved.get("durable") is True:
                saved_timer_id = canonical_scheduled_task_id(saved.get("timer_id"))

        async def follow() -> None:
            # An undelivered expiry leaves the saved deadline to wake the session.
            if await _follow(config, current, deadline, read, wake):
                await clear_deadline()

        result.update(
            config.model_dump(include={"interval_seconds", "deadline_seconds", "repeat"}),
            watch_id=watch_id,
            status="waiting",
            durable=False,
            deadline_saved=saved_timer_id is not None,
            warning=(
                "This wait runs in the runner. If the runner restarts it is lost, and the "
                "server wakes you soon after the deadline instead."
                if saved_timer_id
                else "This wait runs in memory and is lost if the runner restarts."
            ),
        )
        return result, follow

    # Reserve before awaiting either the provider or the turn actor. Session close owns both.
    initial = asyncio.create_task(prepare())
    watch._register_admitted_watch(conversation_id, watch_id, initial)
    try:
        answer, error = await watch._await_owned_step(
            conversation_id, watch_id, initial, cancel_error="wait registration cancelled"
        )
        if error:
            return json.dumps({"error": error})
        result, follow = answer
        if follow is not None:
            task = asyncio.create_task(follow(), name=f"wait-{watch_id}")
            app.register_timer(conversation_id, watch_id, task)
            if saved_timer_id is not None:
                watch._explicit_cancel_cleanup[task] = clear_deadline
            task.add_done_callback(
                lambda done: watch._unregister_if_owned(conversation_id, watch_id, done)
            )
        return json.dumps(result)
    except DeferredWakeActorUnavailable as exc:
        return json.dumps({"error": str(exc)})
    finally:
        watch._unregister_if_owned(conversation_id, watch_id, initial)

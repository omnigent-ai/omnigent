"""Runner-side recovery of sub-agent work after a parent session's inbox is recreated."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from collections.abc import Callable, Coroutine, Mapping
from typing import TYPE_CHECKING, Any, Protocol

if TYPE_CHECKING:
    from omnigent.runner.app import _SessionSnapshot

import httpx
from fastapi import FastAPI

from omnigent.runner.native.orchestration import _SESSION_METADATA_PARAMS
from omnigent.runner.subagent_work import (
    _SUBAGENT_TERMINAL_STATUSES,
    SubagentFollowUpTarget,
    _child_session_parents,
    _deliver_subagent_completion,
    _drained_delivered_subagent_children,
    _recover_subagent_results_from_server,
    _subagent_recovery_done,
    _subagent_recovery_locks,
    _subagent_work_by_child,
    _SubagentRecoveryReadError,
    _SubagentWorkEntry,
    discard_refused_person_turn,
    get_subagent_work,
    is_framework_message,
    list_subagent_work,
    register_subagent_work,
    start_subagent_follow_up,
    subagent_follow_up_can_start,
    undelivered_subagent_dispatch_id,
)
from omnigent.util.http_retry import wait_out_rate_limits
from omnigent.util.json_types import JsonObject as _JsonObject

_logger = logging.getLogger("omnigent.runner.app")


class _ScheduleSubagentWakeFn(Protocol):
    def __call__(self, entry: _SubagentWorkEntry, *, is_rewake: bool = False) -> None: ...


class _ResolveSubagentFollowUpFn(Protocol):
    def __call__(
        self, conv_id: str, body: Mapping[str, object], *, native: bool
    ) -> Coroutine[Any, Any, SubagentFollowUpTarget | None]: ...


@dataclasses.dataclass(frozen=True)
class SubagentRecovery:
    """Sub-agent recovery helpers the rest of the runner app calls."""

    cancel_subagent_recovery: Callable[[str], Coroutine[Any, Any, None]]
    deliver_retained_subagent_results: Callable[[str], None]
    ensure_subagent_work_entry: Callable[[str], Coroutine[Any, Any, _SubagentWorkEntry | None]]
    parent_is_nested_subagent: Callable[[_SubagentWorkEntry], Coroutine[Any, Any, bool]]
    recover_sub_agent_name: Callable[[str], Coroutine[Any, Any, str | None]]
    recover_undrained_subagent_results: Callable[[str], Coroutine[Any, Any, None]]
    start_subagent_recovery: Callable[[str], asyncio.Task[None]]
    resolve_subagent_follow_up: _ResolveSubagentFollowUpFn
    start_subagent_follow_up: Callable[[SubagentFollowUpTarget | None], _SubagentWorkEntry | None]
    discard_refused_follow_up: Callable[[str], bool]


def build_subagent_recovery(
    app: FastAPI,
    *,
    _background_tasks: set[asyncio.Task[Any]],
    _schedule_subagent_wake: _ScheduleSubagentWakeFn,
    _session_inboxes: dict[str, asyncio.Queue[_JsonObject]],
    _session_snapshot: Callable[[str], Coroutine[Any, Any, _SessionSnapshot]],
    _session_sub_agent_names: dict[str, str],
    _subagent_recovery_tasks: dict[str, asyncio.Task[None]],
    server_client: httpx.AsyncClient,
) -> SubagentRecovery:
    """Build the sub-agent recovery helpers over the runner app's session state.

    The keyword arguments are the runner app's shared session state and helpers.
    """

    async def _recover_sub_agent_name(conv_id: str) -> str | None:
        cached = _session_sub_agent_names.get(conv_id)
        if cached:
            return cached
        try:
            snapshot = await _session_snapshot(conv_id)
        except Exception:  # noqa: BLE001 — best-effort recovery
            return None
        name = snapshot.sub_agent_name if snapshot is not None else None
        if name:
            _session_sub_agent_names[conv_id] = name
        return name

    async def _ensure_subagent_work_entry(conv_id: str) -> _SubagentWorkEntry | None:
        existing = get_subagent_work(conv_id)
        if existing is not None:
            return existing
        if conv_id in _drained_delivered_subagent_children:
            return None
        try:
            snapshot = await _session_snapshot(conv_id)
        except Exception:  # noqa: BLE001 — best-effort recovery
            return None
        parent_id = snapshot.parent_session_id
        if not parent_id or parent_id == conv_id:
            return None
        agent = snapshot.sub_agent_name or snapshot.agent_name or "sub-agent"
        return register_subagent_work(
            parent_session_id=parent_id,
            child_session_id=conv_id,
            agent=agent,
            title=snapshot.sub_agent_name or "",
            wrapper_label=snapshot.wrapper_label,
        )

    async def _parent_accepts_follow_up(parent_id: str) -> bool:
        """
        Whether a parent can still be handed a follow-up result.

        A deleted or archived parent is left alone. An unreadable parent is
        treated as live, so a transient read failure never drops a result.

        :param parent_id: Parent session id, e.g. ``"conv_parent123"``.
        :returns: ``False`` only for a parent the server reports gone or archived.
        """
        try:
            resp = await wait_out_rate_limits(
                lambda: server_client.get(
                    f"/v1/sessions/{parent_id}", params=_SESSION_METADATA_PARAMS, timeout=10.0
                )
            )
            if resp.status_code == 404:
                return False
            body = resp.json() if resp.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return True
        return not (isinstance(body, dict) and body.get("archived") is True)

    async def _read_child_session(conv_id: str) -> Mapping[str, object]:
        """Read a child's current title and labels, or nothing when unreadable."""
        from omnigent.runner.tool_dispatch import _get_session_metadata

        try:
            resp = await _get_session_metadata(server_client, conv_id, timeout=10.0)
            body = resp.json() if resp.status_code == 200 else None
        except (httpx.HTTPError, ValueError):
            return {}
        return body if isinstance(body, dict) else {}

    async def _resolve_subagent_follow_up(
        conv_id: str, body: Mapping[str, object], *, native: bool
    ) -> SubagentFollowUpTarget | None:
        """
        Find the parent a turn started directly in a sub-agent session reports to.

        A parent's dispatch registers work before it posts, so a message that
        finds no live dispatch was sent to the child by a person, typically
        answering the child's question in its own session. Framework messages
        are skipped, so a child woken by its own sub-agent or a timer never
        reports that turn upward.

        :param conv_id: Session receiving the message, e.g. ``"conv_child456"``.
        :param body: The runner message body.
        :param native: Whether the session runs a native harness.
        :returns: The follow-up target, or ``None`` when the turn is not one.
        """
        if is_framework_message(body) or not subagent_follow_up_can_start(conv_id, native=native):
            return None
        snapshot = await _session_snapshot(conv_id)
        parent_id = snapshot.parent_session_id
        if not parent_id or parent_id == conv_id:
            return None
        if not await _parent_accepts_follow_up(parent_id):
            _logger.info(
                "Not reporting sub-agent follow-up turn; parent=%s is archived or deleted",
                parent_id,
                extra={"session_id": conv_id},
            )
            return None
        from omnigent.runner.tool_dispatch import _parse_session_title

        child = await _read_child_session(conv_id)
        raw_title = child.get("title")
        parsed = _parse_session_title(raw_title if isinstance(raw_title, str) else None)
        meta = _child_session_parents.get(conv_id)
        if meta is not None and meta.parent_id == parent_id:
            agent, title = meta.tool, meta.session_name
        else:
            agent = parsed.agent or snapshot.sub_agent_name or snapshot.agent_name or "sub-agent"
            title = parsed.title or ""
        labels = child.get("labels")
        outstanding = (
            undelivered_subagent_dispatch_id(labels) if isinstance(labels, Mapping) else None
        )
        caller = body.get("caller_user_id")
        return SubagentFollowUpTarget(
            parent_session_id=parent_id,
            child_session_id=conv_id,
            agent=agent,
            title=title,
            wrapper_label=snapshot.wrapper_label,
            created_by=caller if isinstance(caller, str) and caller else None,
            # A dispatch the runner lost (e.g. a restart) is resumed, not reported anew.
            resumed_dispatch_id=outstanding,
            native=native,
        )

    def _stamp_follow_up_dispatch(entry: _SubagentWorkEntry) -> None:
        """
        Stamp a follow-up's id like a dispatch so restart recovery and receipts agree.

        The write is queued now, in order with every other dispatch-id write for
        the child, so a stalled stamp cannot land over a later dispatch's id.

        :param entry: The follow-up whose id is written.
        """
        from omnigent.runner.tool_dispatch import _stamp_subagent_dispatch_id

        child_id = entry.child_session_id
        stamp = _stamp_subagent_dispatch_id(server_client, child_id, entry.work_id)

        def _report(done: asyncio.Task[str | None]) -> None:
            # Live delivery does not depend on the stamp; only recovery does.
            if done.cancelled():
                return
            exc = done.exception()
            error = repr(exc) if exc is not None else done.result()
            if error is not None:
                _logger.warning(
                    "Sub-agent follow-up dispatch-id stamp failed for child=%s: %s",
                    child_id,
                    error,
                    extra={"session_id": child_id},
                )

        _background_tasks.add(stamp)
        stamp.add_done_callback(_background_tasks.discard)
        stamp.add_done_callback(_report)

    def _start_subagent_follow_up(
        target: SubagentFollowUpTarget | None,
    ) -> _SubagentWorkEntry | None:
        """
        Track a resolved follow-up once its message is accepted into a turn.

        :param target: The resolved follow-up, or ``None`` when there is none.
        :returns: The registered entry, or ``None``.
        """
        if target is None:
            return None
        entry = start_subagent_follow_up(target)
        if entry is None:
            return None
        if entry.follow_up:
            _stamp_follow_up_dispatch(entry)
        # A parent idle since a restart has no inbox here until something
        # initializes it; recovery creates it, so this result reaches it and wakes it.
        if entry.parent_session_id not in _session_inboxes:
            _start_subagent_recovery(entry.parent_session_id)
        return entry

    def _discard_refused_follow_up(conv_id: str) -> bool:
        """
        Drop the follow-up of a person's message the harness never received.

        A new follow-up's stamped id also gets a receipt, so restart recovery
        never reports it; a resumed dispatch stays outstanding as before.

        :param conv_id: Child session whose turn was refused, e.g. ``"conv_child456"``.
        :returns: Whether a follow-up was dropped.
        """
        from omnigent.runner.tool_dispatch import _record_subagent_receipt

        entry = discard_refused_person_turn(conv_id)
        if entry is None:
            return False
        if entry.follow_up:
            receipt = asyncio.create_task(
                _record_subagent_receipt(server_client, conv_id, entry.work_id),
                name=f"subagent-refused-follow-up-receipt:{conv_id}",
            )
            _background_tasks.add(receipt)
            receipt.add_done_callback(_background_tasks.discard)
        return True

    async def _parent_is_nested_subagent(entry: _SubagentWorkEntry) -> bool:
        """
        Return whether an undelivered result's parent is itself a sub-agent.

        A mirrored claude-native sub-agent never runs on this runner, so its
        inbox never exists here and retrying its children's terminal status
        every 30 s buys nothing. The inbox record is redundant for that
        topology: the child's result reaches the parent natively inside the
        Claude process. The status is acknowledged and the entry kept, so a
        sub-agent parent that does run here later still receives it when its
        inbox is created (``_deliver_retained_subagent_results``). An unreadable
        parent snapshot reads as a top-level parent, so the retry contract still
        covers a parent that lives elsewhere or is re-initializing after a
        restart.

        :param entry: Terminal work entry whose parent inbox was missing.
        :returns: ``True`` when the parent's snapshot names its own parent.
        """
        snapshot = await _session_snapshot(entry.parent_session_id)
        return snapshot.ok and snapshot.parent_session_id is not None

    def _deliver_retained_subagent_results(parent_id: str) -> None:
        """
        Hand over results acknowledged while ``parent_id`` had no inbox here.

        A terminal child whose sub-agent parent had no inbox here is
        acknowledged with its entry kept undelivered. If that parent later
        runs on this runner, creating its inbox delivers those entries and
        wakes it, as the forwarder's pending retry used to the moment the inbox
        appeared. A parent that never runs here keeps the entry undelivered;
        for a claude-native mirror the result already reached it natively.
        Idempotent: delivered entries are skipped.

        :param parent_id: Parent whose inbox now exists, e.g. ``"conv_parent123"``.
        :returns: None.
        """
        for entry in list_subagent_work(parent_id):
            if entry.status not in _SUBAGENT_TERMINAL_STATUSES or entry.delivered:
                continue
            if _deliver_subagent_completion(entry).delivered_now:
                _schedule_subagent_wake(entry)

    async def _run_subagent_recovery(parent_id: str) -> None:
        """
        Re-queue terminal child results lost with a runner process restart.

        The parent inbox is a process-local queue, so a result queued before
        a restart but not yet drained would otherwise vanish. Runs once per
        parent per process; pending recovered work is refreshed by the periodic
        sweep. A failed server read is retried before the next ``sys_read_inbox``
        drain. The inbox is created here when missing: after a reconnect the
        server can dispatch a pending message before it re-initializes the session,
        and that turn's drain
        must still see the recovered results. Results acknowledged while this
        parent had no inbox here are handed over first, on every call.

        :param parent_id: Parent session whose inbox was recreated, e.g.
            ``"conv_parent123"``.
        :returns: None.
        """
        _session_inboxes.setdefault(parent_id, asyncio.Queue())
        _deliver_retained_subagent_results(parent_id)
        if parent_id in _subagent_recovery_done:
            return
        lock = _subagent_recovery_locks.setdefault(parent_id, asyncio.Lock())
        async with lock:
            if parent_id in _subagent_recovery_done:
                return
            try:
                await _recover_subagent_results_from_server(
                    server_client=server_client,
                    parent_id=parent_id,
                    schedule_wake=_schedule_subagent_wake,
                )
            except (httpx.HTTPError, _SubagentRecoveryReadError, ValueError):
                _logger.warning(
                    "Failed to recover undrained sub-agent results for %s",
                    parent_id,
                    exc_info=True,
                    extra={"session_id": parent_id},
                )
                return
            _subagent_recovery_done.add(parent_id)

    def _start_subagent_recovery(parent_id: str) -> asyncio.Task[None]:
        """Return the session-owned single-flight restart recovery task."""
        task = _subagent_recovery_tasks.get(parent_id)
        if task is not None and not task.done():
            return task
        _subagent_recovery_tasks.pop(parent_id, None)
        task = asyncio.create_task(
            _run_subagent_recovery(parent_id),
            name=f"subagent-recovery:{parent_id}",
        )
        _subagent_recovery_tasks[parent_id] = task
        _background_tasks.add(task)

        def _drop_completed_recovery(done: asyncio.Task[None]) -> None:
            _background_tasks.discard(done)
            if _subagent_recovery_tasks.get(parent_id) is done:
                _subagent_recovery_tasks.pop(parent_id, None)

        task.add_done_callback(_drop_completed_recovery)
        return task

    async def _cancel_subagent_recovery(parent_id: str) -> None:
        """Stop recovery before deleting its session-local inbox and markers."""
        task = _subagent_recovery_tasks.pop(parent_id, None)
        if task is None:
            return
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        except Exception:  # recovery failure must not block session deletion
            _logger.warning(
                "Sub-agent recovery failed while deleting session %s",
                parent_id,
                exc_info=True,
                extra={"session_id": parent_id},
            )

    async def _recover_undrained_subagent_results(parent_id: str) -> None:
        """Await the session-owned single-flight restart recovery task."""
        await asyncio.shield(_start_subagent_recovery(parent_id))

    app.state.recover_undrained_subagent_results = _recover_undrained_subagent_results

    async def _reconcile_pending_subagent_results() -> None:
        """Refresh only recovered work with no local execution or completion edge."""
        parents = {
            entry.parent_session_id
            for entry in list(_subagent_work_by_child.values())
            if entry.status == "waiting"
        }
        for parent_id in parents:
            if not any(entry.status == "waiting" for entry in list_subagent_work(parent_id)):
                continue
            _subagent_recovery_done.discard(parent_id)
            await _recover_undrained_subagent_results(parent_id)

    app.state.reconcile_pending_subagent_results = _reconcile_pending_subagent_results

    return SubagentRecovery(
        cancel_subagent_recovery=_cancel_subagent_recovery,
        deliver_retained_subagent_results=_deliver_retained_subagent_results,
        ensure_subagent_work_entry=_ensure_subagent_work_entry,
        parent_is_nested_subagent=_parent_is_nested_subagent,
        recover_sub_agent_name=_recover_sub_agent_name,
        recover_undrained_subagent_results=_recover_undrained_subagent_results,
        start_subagent_recovery=_start_subagent_recovery,
        resolve_subagent_follow_up=_resolve_subagent_follow_up,
        start_subagent_follow_up=_start_subagent_follow_up,
        discard_refused_follow_up=_discard_refused_follow_up,
    )

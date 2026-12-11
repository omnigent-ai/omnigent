"""Archive the idle sessions an automation's runs started, each time it runs.

An automation with ``idle_archive_minutes`` set archives, at the start of each run,
the sessions its earlier runs launched that have had no activity for that long. Those
are the members of its recent run sessions' families (the sessions a trigger worker or
``sys_session_create`` call joins) labelled as launched by the automation. Archiving
them frees room in a family that new workers would otherwise fill.

The pass reads only the automation's newest :data:`RUN_SESSION_SCAN` runs and their
families, so it is bounded however many sessions the owner has, and does nothing for
an automation without the setting or while ``automation_idle_archive`` is off. It
never raises: a failure is logged and the run goes ahead.
"""

from __future__ import annotations

import asyncio
import logging
import time
from types import SimpleNamespace
from typing import Any

from starlette.requests import Request

from omnigent.entities import Conversation, ScheduledTask
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.feature_flags import Feature
from omnigent.stores.conversation_store import (
    SCHEDULED_TASK_LAUNCH_LABEL_KEY,
    pinned_label_key,
)
from omnigent.util.uuid import normalize_uuid

_logger = logging.getLogger(__name__)

# How many of the automation's newest runs have their sessions' families checked.
RUN_SESSION_SCAN = 10
# The most sessions one run archives; the rest wait for the next run.
MAX_ARCHIVES_PER_RUN = 25


def _same_id(left: str | None, right: str | None) -> bool:
    return left is not None and (normalize_uuid(left) or left) == (normalize_uuid(right) or right)


def _is_busy(session: Conversation) -> bool:
    """Whether *session* shows a turn in progress, or waits on an approval or a question."""
    from omnigent.server.scheduled.fire import _session_is_busy

    return _session_is_busy(session.id, session)


def idle_launched_sessions(
    task: ScheduledTask,
    *,
    scheduled_task_store: Any,
    conversation_store: Any,
    idle_before: int,
) -> list[Conversation]:
    """The sessions *task*'s runs launched that have been idle since *idle_before*.

    Oldest activity first, at most :data:`MAX_ARCHIVES_PER_RUN`. Skips the run sessions
    themselves, archived, busy and owner-pinned sessions, and any session on a runner
    another live member of its family uses, since archiving stops the runner. Blocking.

    :param task: The automation, whose ``id`` the launched sessions are labelled with.
    :param scheduled_task_store: Lists the automation's newest runs.
    :param conversation_store: Reads the run sessions and their families.
    :param idle_before: Epoch seconds; a session updated after it is not idle.
    :returns: The sessions to archive.
    """
    runs, _ = scheduled_task_store.list_runs(task.id, limit=RUN_SESSION_SCAN)
    root_ids = {run.conversation_id for run in runs if run.conversation_id}
    if task.session_id:
        root_ids.add(task.session_id)
    if not root_ids:
        return []
    roots = conversation_store.get_conversations(sorted(root_ids))
    root_keys = {normalize_uuid(root_id) or root_id for root_id in root_ids}
    family_ids = sorted({root.family_id for root in roots.values() if root.family_id})
    if not family_ids:
        return []
    families = conversation_store.get_session_families(family_ids)
    pin_key = pinned_label_key(task.user_id)
    candidates: list[Conversation] = []
    kept_runners: set[str] = set()
    for members in families.values():
        for member in members:
            launched = _same_id(member.labels.get(SCHEDULED_TASK_LAUNCH_LABEL_KEY), task.id)
            if (
                launched
                and not member.archived
                and (normalize_uuid(member.id) or member.id) not in root_keys
                and member.updated_at <= idle_before
                and not member.labels.get(pin_key)
                and not _is_busy(member)
            ):
                candidates.append(member)
            elif not member.archived and member.runner_id is not None:
                kept_runners.add(member.runner_id)
    idle = [member for member in candidates if member.runner_id not in kept_runners]
    idle.sort(key=lambda member: (member.updated_at, member.id))
    return idle[:MAX_ARCHIVES_PER_RUN]


async def archive_idle_launched_sessions(
    task: ScheduledTask,
    *,
    app_state: Any,
    scheduled_task_store: Any,
    conversation_store: Any,
    now: int | None = None,
) -> int:
    """Archive the sessions *task*'s runs launched that its idle time has passed.

    Goes through the session routes' owner archive, so each session is checked as the
    owner's, archived only if still idle on the same runner, and torn down as a hand
    archive would be. Never raises.

    :param task: The automation about to run.
    :param app_state: The server's ``app.state``, with ``feature_flags`` and the
        registered ``session_archive``.
    :param scheduled_task_store: Lists the automation's newest runs.
    :param conversation_store: Reads the run sessions and their families.
    :param now: Epoch seconds to measure idleness from; ``None`` uses the clock.
    :returns: How many sessions were archived.
    """
    minutes = task.idle_archive_minutes
    if minutes is None:
        return 0
    flags = getattr(app_state, "feature_flags", None)
    archive = getattr(app_state, "session_archive", None)
    if flags is None or archive is None or not flags.enabled(Feature.AUTOMATION_IDLE_ARCHIVE):
        return 0
    idle_before = (int(time.time()) if now is None else now) - minutes * 60
    try:
        idle = await asyncio.to_thread(
            idle_launched_sessions,
            task,
            scheduled_task_store=scheduled_task_store,
            conversation_store=conversation_store,
            idle_before=idle_before,
        )
    except Exception:
        _logger.warning(
            "could not find idle sessions automation %s launched", task.id, exc_info=True
        )
        return 0
    # The owner archive reads only the app state and headers from its request.
    request = Request({"type": "http", "app": SimpleNamespace(state=app_state), "headers": []})
    owner = task.user_id or RESERVED_USER_LOCAL
    archived = 0
    for session in idle:
        try:
            if await archive(
                request, owner, session.id, expected_runner=session, idle_before=idle_before
            ):
                archived += 1
        except Exception as exc:
            _logger.info(
                "automation %s kept idle session %s: %s", task.id, session.id, exc, exc_info=True
            )
    if archived:
        _logger.info(
            "automation %s archived %d session(s) idle for %d minutes", task.id, archived, minutes
        )
    return archived

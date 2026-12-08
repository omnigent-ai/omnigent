"""Drain ticket events into the existing durable session-input queue.

Urgent events wake the project's main conversation at once and carry any batched
events with them; the rest wait for one periodic digest turn. With a project's
``role_wake_digest`` setting on, an agent's routine ticket turns for a role wait too
and go out together; see :mod:`omnigent.server.role_wake_digest`.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import random
import time
import uuid
from collections import Counter
from typing import Any, Literal

from omnigent.db.db_models import current_workspace_id, workspace_scope
from omnigent.entities.project import Project, ProjectIdentity
from omnigent.server import session_queue_stats
from omnigent.server.project_orchestrator import (
    ticket_batch_message,
    ticket_comment_for_worker_message,
    ticket_gate_label_for_merger_message,
    ticket_gate_label_for_worker_message,
)
from omnigent.server.project_router import (
    choose_router,
    project_identities,
    router_session_id,
    router_session_ids,
)
from omnigent.server.role_wake_digest import (
    digest_stable_id,
    held_turns_message,
    role_wake_digest,
)
from omnigent.server.session_delivery import deliver_to_session
from omnigent.server.startup_inputs import ManagedStartupInputs
from omnigent.server.ticket_responder import (
    ROUTER,
    assignee_name,
    copy_source,
    responder_order,
)
from omnigent.server.ticket_review import APPROVED_LABEL, REVIEWER_NAME
from omnigent.stores.project_store import ProjectStore
from omnigent.stores.project_ticket_store import ProjectTicketStore

_logger = logging.getLogger(__name__)
# How many copies of copies a comment follows back to the real session.
_COPY_CHAIN_MAX = 8
# The persona that lands approved commits; told when a sign-off unblocks one.
MERGER_NAME = "Merger"

DIGEST_SECONDS_ENV = "OMNIGENT_ORCHESTRATOR_DIGEST_SECONDS"
DEFAULT_DIGEST_SECONDS = 180.0
WORKER_REPLY_SECONDS_ENV = "OMNIGENT_TICKET_WORKER_REPLY_SECONDS"
DEFAULT_WORKER_REPLY_SECONDS = 600.0
# A person's routine ticket edits reach the router at most this often: the first after
# a quiet spell goes at once, and the rest of a burst follows together.
PERSON_EDIT_SECONDS_ENV = "OMNIGENT_TICKET_PERSON_EDIT_SECONDS"
DEFAULT_PERSON_EDIT_SECONDS = 15.0
# A project whose updates couldn't be delivered waits before the next try: 5 s, doubling
# to 5 min, each shortened by up to a fifth so many projects don't retry in step.
RETRY_BASE_SECONDS = 5.0
RETRY_MAX_SECONDS = 300.0
RETRY_JITTER = 0.2
# Updates still undelivered after this long are given up: marked undeliverable and logged.
GIVE_UP_SECONDS_ENV = "OMNIGENT_TICKET_NOTIFICATION_GIVE_UP_SECONDS"
DEFAULT_GIVE_UP_SECONDS = 24 * 3600.0
# How often the give-up sweep runs; it reads every overdue update in one query.
GIVE_UP_SWEEP_SECONDS = 60.0

# A sent update the router hasn't read holds the next batch back at most this long.
FOLD_WHILE_UNREAD_SECONDS = 120.0
# While backing off, how often to look for a new router, e.g. a healed Lead.
ROUTER_CHECK_SECONDS = 30.0
# Held role turns that nothing could take are tried again this much later.
HELD_RETRY_SECONDS = 60
DeliveryOutcome = Literal["delivered", "idle", "failed"]


def _env_seconds(name: str, default: float) -> float:
    raw = os.environ.get(name, "").strip()
    try:
        return max(0.0, float(raw)) if raw else default
    except ValueError:
        _logger.warning("Ignoring invalid %s=%r", name, raw)
        return default


def _adds_gate_label(event: dict[str, Any]) -> bool:
    """A person's edit that added a sign-off label such as ``risk-ok``."""
    return event["kind"] == "updated" and bool(event["payload"].get("gate_labels_added"))


def _routes_to_workers(event: dict[str, Any]) -> bool:
    """A person's new comment or sign-off label, not yet answered by or escalated past the
    ticket's workers."""
    return (
        event["urgent"]
        and (event["kind"] == "comment" or _adds_gate_label(event))
        and event["session_id"] is None
        and event["agent_id"] is None
        and not event.get("escalated")
    )


def _batch_stable_id(events: list[dict[str, Any]]) -> str:
    """One event keeps its own ID; a batch hashes its members so a retry dedupes exactly."""
    if len(events) == 1:
        return str(events[0]["id"])
    joined = ",".join(sorted(str(event["id"]) for event in events))
    return hashlib.sha256(joined.encode()).hexdigest()[:32]


def person_label(permission_store: Any, user_id: str) -> str:
    """A person as a turn names them: ``Name (sign-in ID)``, or the sign-in ID alone."""
    name = user_id
    if permission_store is not None:
        try:
            name = permission_store.display_names([user_id]).get(user_id) or user_id
        except Exception:
            _logger.warning("Could not look up the name of %s", user_id, exc_info=True)
    # One line: the name heads the turn, ahead of the person's own text.
    name = " ".join(str(name).split()) or user_id
    return user_id if name == user_id else f"{name} ({user_id})"


class ProjectTicketNotifications:
    def __init__(
        self,
        tickets: ProjectTicketStore,
        projects: ProjectStore,
        inputs: ManagedStartupInputs,
        *,
        digest_seconds: float | None = None,
        worker_reply_seconds: float | None = None,
        person_edit_seconds: float | None = None,
        give_up_seconds: float | None = None,
        rng: random.Random | None = None,
    ) -> None:
        self.tickets = tickets
        self.projects = projects
        self.inputs = inputs
        self.digest_seconds = (
            _env_seconds(DIGEST_SECONDS_ENV, DEFAULT_DIGEST_SECONDS)
            if digest_seconds is None
            else digest_seconds
        )
        self.worker_reply_seconds = (
            _env_seconds(WORKER_REPLY_SECONDS_ENV, DEFAULT_WORKER_REPLY_SECONDS)
            if worker_reply_seconds is None
            else worker_reply_seconds
        )
        self.person_edit_seconds = (
            _env_seconds(PERSON_EDIT_SECONDS_ENV, DEFAULT_PERSON_EDIT_SECONDS)
            if person_edit_seconds is None
            else person_edit_seconds
        )
        self.give_up_seconds = (
            _env_seconds(GIVE_UP_SECONDS_ENV, DEFAULT_GIVE_UP_SECONDS)
            if give_up_seconds is None
            else give_up_seconds
        )
        # When each project last delivered a person's edits; in memory, so a restart
        # only delivers the next one at once.
        self._person_delivered_at: dict[tuple[str, str], float] = {}
        # Each failing project's consecutive failures and next try; in memory, so a restart
        # retries at once, and the give-up sweep still bounds how long anything waits.
        self._retry: dict[tuple[str, str], tuple[int, float]] = {}
        # The router each backing-off project last failed to reach, and its owner.
        self._failed_router: dict[tuple[Any, str], tuple[str, str | None]] = {}
        self._router_checked_at: dict[tuple[Any, str], float] = {}
        # Projects whose digest setting stretches the Lead's own digest, as last read; in
        # memory, so a restart's first digest for one uses the default interval.
        self._lead_digest_seconds: dict[tuple[Any, str], float] = {}
        self._swept_at = 0.0
        self._random = rng or random.Random()
        self._wake = asyncio.Event()
        self._task: asyncio.Task[None] | None = None

    def start(self, app: Any) -> None:
        async def run() -> None:
            while True:
                try:
                    await self.flush_page(app)
                except Exception:
                    _logger.exception("Could not queue project ticket updates")
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._wake.wait(), timeout=5)
                self._wake.clear()

        self._task = asyncio.create_task(run(), name="project-ticket-notifications")

    def wake(self) -> None:
        self._wake.set()

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def flush_page(self, app: Any, *, force_digest: bool = False) -> None:
        """Deliver projects with an urgent event, or whose oldest batched event is due.

        A project whose delivery failed waits out its backoff first, unless *force_digest*
        flushes everything now; updates nobody could take within :attr:`give_up_seconds`
        are given up.
        """
        now = time.time()
        await asyncio.to_thread(
            self.tickets.escalate_unanswered, before=int(now - self.worker_reply_seconds)
        )
        if now - self._swept_at >= GIVE_UP_SWEEP_SECONDS:
            self._swept_at = now
            await self._give_up_stale(now)
        pending = await asyncio.to_thread(self.tickets.pending_notification_projects)
        waiting = {(project["workspace_id"], project["project_id"]) for project in pending}
        for key in [key for key in self._retry if key not in waiting]:
            del self._retry[key]
            self._failed_router.pop(key, None)
            self._router_checked_at.pop(key, None)
        for project in pending:
            key = (project["workspace_id"], project["project_id"])
            due_before = now - self._lead_digest_seconds.get(key, self.digest_seconds)
            person_due = self._person_edits_due(project, now)
            digest_due = force_digest or project["oldest_at"] <= due_before or person_due
            if not (project["urgent"] or digest_due):
                continue
            retry = self._retry.get(key)
            if retry is not None and now < retry[1] and not force_digest:
                # Looked up at most every ROUTER_CHECK_SECONDS, so backing off stays cheap.
                if now - self._router_checked_at.get(key, 0.0) < ROUTER_CHECK_SECONDS:
                    continue
                self._router_checked_at[key] = now
                if not await self._router_changed(app, key):
                    continue
                # A healed or replaced router can take the updates now.
                self._retry.pop(key, None)
            if project.get("person_edits"):
                self._person_delivered_at[key] = now
            with workspace_scope(project["workspace_id"]):
                try:
                    outcome = await self._deliver_project(
                        app, project["project_id"], digest_due=digest_due
                    )
                except Exception:
                    # Undelivered events stay pending; a failed session uses its normal UI.
                    _logger.exception(
                        "Could not deliver ticket events for project %s", project["project_id"]
                    )
                    outcome = "failed"
            self._record_outcome(key, outcome, now)
        await self._deliver_due_holds(app, now)

    def retry_delay(self, failures: int) -> float:
        """Seconds to wait after *failures* consecutive failed deliveries, jittered down."""
        delay = min(RETRY_MAX_SECONDS, RETRY_BASE_SECONDS * 2 ** max(0, failures - 1))
        return delay * self._random.uniform(1 - RETRY_JITTER, 1)

    def _record_outcome(self, key: tuple[str, str], outcome: DeliveryOutcome, now: float) -> None:
        if outcome != "failed":
            self._retry.pop(key, None)
            return
        failures = self._retry.get(key, (0, now))[0] + 1
        delay = self.retry_delay(failures)
        self._retry[key] = (failures, now + delay)
        _logger.debug(
            "Ticket updates for project %s not delivered (%d in a row); next try in %.0f s",
            key[1],
            failures,
            delay,
        )

    async def _give_up_stale(self, now: float) -> None:
        """Mark updates nobody could take within the cap undeliverable, logged per project."""
        try:
            given_up = await asyncio.to_thread(
                self.tickets.give_up_stale_notifications, before=int(now - self.give_up_seconds)
            )
        except Exception:
            _logger.exception("Could not give up stale ticket updates")
            return
        by_project = Counter((event["workspace_id"], event["project_id"]) for event in given_up)
        for (workspace_id, project_id), count in by_project.items():
            events = [
                event
                for event in given_up
                if (event["workspace_id"], event["project_id"]) == (workspace_id, project_id)
            ]
            tickets = sorted({event["ticket_id"] for event in events})
            _logger.warning(
                "Gave up on %d ticket update(s) for project %s (workspace %s), tickets %s: "
                "the project's router couldn't take them within %.0f h (oldest from %d)",
                count,
                project_id,
                workspace_id,
                ", ".join(tickets[:10]) + (" …" if len(tickets) > 10 else ""),
                self.give_up_seconds / 3600,
                min(event["created_at"] for event in events),
            )

    def _person_edits_due(self, project: dict[str, Any], now: float) -> bool:
        """Whether a person's pending routine edits should reach the router now."""
        if not project.get("person_edits"):
            return False
        last = self._person_delivered_at.get((project["workspace_id"], project["project_id"]))
        return last is None or last <= now - self.person_edit_seconds

    async def deliver_to_session(
        self,
        app: Any,
        project: Project,
        session_id: str,
        *,
        stable_id: str,
        text: str,
        automatic: str | None = None,
        routine: bool = False,
    ) -> bool:
        """
        Queue one user turn on a session in ``project`` and wake it if idle.

        :param routine: The turn comes from an agent's ticket activity. With the project's
            ``role_wake_digest`` setting on, a role's turn is held and goes out with the
            others held for it in one digest. Any other turn to the session takes the
            held ones along.
        :returns: ``True`` once something will drain the turn, or it is held. Sessions
            that are missing, archived or outside the project return ``False``.
        """
        if routine and await self._hold_for_digest(
            app, project, session_id, stable_id=stable_id, text=text
        ):
            return True
        # The session is being woken anyway, so what is held for it goes first, ahead of
        # the turn that may refer to it.
        try:
            await self._deliver_held(app, session_id, now=time.time(), project=project)
        except Exception:
            _logger.warning("Could not send held turns to %s", session_id, exc_info=True)
        return await self._deliver_now(
            app, project, session_id, stable_id=stable_id, text=text, automatic=automatic
        )

    async def _deliver_now(
        self,
        app: Any,
        project: Project,
        session_id: str,
        *,
        stable_id: str,
        text: str,
        automatic: str | None = None,
    ) -> bool:
        conversation = await asyncio.to_thread(
            self.inputs.conversations.get_conversation, session_id
        )
        if conversation is None or conversation.archived or conversation.project_id != project.id:
            return False
        return await deliver_to_session(
            app,
            self.inputs,
            session_id,
            text,
            user_id=project.user_id,
            stable_id=stable_id,
            automatic=automatic,
        )

    async def _hold_for_digest(
        self, app: Any, project: Project, session_id: str, *, stable_id: str, text: str
    ) -> bool:
        """Hold a routine turn for a role when the project's digest setting is on.

        :returns: ``True`` when the turn is held; anything else is delivered at once.
        """
        setting = role_wake_digest(project.config)
        if setting is None:
            return False
        try:
            identity = next(
                (
                    identity
                    for identity in await project_identities(app, project)
                    if identity.active_session_id == session_id
                ),
                None,
            )
            if identity is None:
                return False
            if not setting.lead and session_id in await router_session_ids(app, project):
                return False
            await asyncio.to_thread(
                self.tickets.hold_role_wake,
                project.id,
                session_id,
                stable_id=stable_id,
                text=text,
                user_id=project.user_id,
                identity_id=identity.id,
                now=int(time.time()),
                delay=int(setting.seconds),
            )
        except Exception:
            # Holding is an optimisation: a turn that can't be held goes now.
            _logger.warning("Could not hold a turn for %s", session_id, exc_info=True)
            return False
        return True

    async def _deliver_due_holds(self, app: Any, now: float) -> None:
        """Send every session whose held turns are due one digest turn."""
        try:
            due = await asyncio.to_thread(self.tickets.due_role_wakes, int(now))
        except Exception:
            _logger.exception("Could not read held role turns")
            return
        for entry in due:
            with workspace_scope(entry["workspace_id"]):
                try:
                    await self._deliver_held(app, entry["session_id"], now=now)
                except Exception:
                    _logger.exception("Could not send held turns to %s", entry["session_id"])

    async def _deliver_held(
        self, app: Any, session_id: str, *, now: float, project: Project | None = None
    ) -> None:
        """Deliver everything held for *session_id* as one turn, then forget it.

        A role whose session was lost gets them in its restored or new session. Turns
        no session can take yet are retried while the role exists, and given up after
        :attr:`give_up_seconds` or once the role is gone.
        """
        held = await asyncio.to_thread(self.tickets.held_role_wakes, session_id)
        if not held:
            return
        first = held[0]
        stable_ids = [turn["stable_id"] for turn in held]
        if project is None:
            project = await self._held_project(first)
        target, role_exists = (
            await self._held_target(app, project, session_id, first["identity_id"])
            if project is not None
            else (None, False)
        )
        if project is not None and target is not None:
            if await self._deliver_now(
                app,
                project,
                target,
                stable_id=digest_stable_id(stable_ids),
                text=held_turns_message([turn["text"] for turn in held]),
            ):
                await asyncio.to_thread(self.tickets.release_role_wakes, session_id, stable_ids)
                return
        within_cap = first["created_at"] > now - self.give_up_seconds
        if (target is not None or role_exists) and within_cap:
            await asyncio.to_thread(
                self.tickets.postpone_role_wakes, session_id, int(now) + HELD_RETRY_SECONDS
            )
            return
        _logger.warning(
            "Gave up on %d held turn(s) for session %s of project %s: no session can take them",
            len(held),
            session_id,
            first["project_id"],
        )
        await asyncio.to_thread(self.tickets.release_role_wakes, session_id, stable_ids)

    async def _held_project(self, turn: dict[str, Any]) -> Project | None:
        """The project held turns belong to, read as its owner then, or as its owner now."""
        project = await asyncio.to_thread(
            self.projects.get, turn["project_id"], user_id=turn["user_id"]
        )
        if project is not None:
            return project
        owner = await asyncio.to_thread(self.tickets.project_owner_id, turn["project_id"])
        if owner is None or owner == turn["user_id"]:
            return None
        return await asyncio.to_thread(self.projects.get, turn["project_id"], user_id=owner)

    async def _held_target(
        self, app: Any, project: Project, session_id: str, identity_id: str | None
    ) -> tuple[str | None, bool]:
        """Where held turns go, and whether their role still exists.

        That is their own session while it is live, else the role's current session,
        restored first as a mention restores it.
        """
        conversation = await asyncio.to_thread(
            self.inputs.conversations.get_conversation, session_id
        )
        if (
            conversation is not None
            and not conversation.archived
            and conversation.project_id == project.id
        ):
            return session_id, True
        if identity_id is None:
            return None, False
        wanted = identity_id.replace("-", "").lower()
        identity = next(
            (
                identity
                for identity in await project_identities(app, project)
                if identity.id.replace("-", "").lower() == wanted
            ),
            None,
        )
        if identity is None:
            return None, False
        if identity.active_session_id and identity.active_session_id != session_id:
            return identity.active_session_id, True
        targets = getattr(app.state, "persona_mention_targets", None)
        if targets is None:
            return None, True
        from omnigent.server.persona_mentions import Mention
        from omnigent.server.project_orchestrator_rollover import _owner_request

        try:
            restored = await targets.open(
                _owner_request(app, uuid.uuid4().hex, None),
                project,
                Mention(identity.id, identity.name),
            )
        except Exception:
            _logger.warning("Could not restore role %s's session", identity.id, exc_info=True)
            return None, True
        return restored, True

    async def _route_to_workers(
        self,
        app: Any,
        project: Project,
        event: dict[str, Any],
        identities: list[ProjectIdentity] | None = None,
    ) -> bool:
        """Hand a person's comment to the one agent it is most likely meant for.

        ``@Name`` mentions are delivered by the comment route; a comment that names the
        router is left for the router. Otherwise the first candidate from
        :func:`responder_order` that is live gets it, and the rest aren't woken.

        :param identities: The project's roles, when the caller already read them.
        :returns: ``True`` when a non-router session will answer it.
        """
        if identities is None:
            identities = await project_identities(app, project)
        mentioned = {
            entry.get("id")
            for entry in event["payload"].get("mentions") or []
            if isinstance(entry, dict)
        }
        if mentioned:
            router = choose_router(project, identities)
            return router.identity_id not in mentioned
        session_ids, context = await asyncio.gather(
            asyncio.to_thread(self.tickets.ticket_session_ids, project.id, event["ticket_id"]),
            asyncio.to_thread(
                self.tickets.person_comment_context,
                project.id,
                event["ticket_id"],
                event["position"],
            ),
        )
        by_name = {identity.name.casefold(): identity for identity in identities}
        reviewer = by_name.get(REVIEWER_NAME.casefold())
        wanted = assignee_name(context["labels"])
        assignee = by_name.get(wanted.casefold()) if wanted else None
        routers = await router_session_ids(app, project)
        order = responder_order(
            linked=session_ids,
            routers=routers,
            reviewer=reviewer.active_session_id if reviewer else None,
            assignee=assignee.active_session_id if assignee else None,
            asker=context["asker"],
            commenters=context["commenters"],
            in_review=bool(context.get("in_review")),
        )
        event = {**event, "person": await self._person_label(app, event)}
        text = (
            ticket_gate_label_for_worker_message(project.id, event)
            if _adds_gate_label(event)
            else ticket_comment_for_worker_message(
                project.id, event, completed=bool(context.get("completed"))
            )
        )
        receivers = (
            {identity.active_session_id for identity in identities if identity.active_session_id}
            | set(session_ids)
            | routers
        )
        for candidate in order:
            if candidate is ROUTER:
                return False
            session_id = candidate
            if candidate != context["asker"]:
                # The session that asked keeps its answer; anyone else must be a real one.
                real = await self._real_receiver(candidate, receivers)
                if real is None:
                    continue
                if real in routers:
                    return False
                session_id = real
            conversation = await asyncio.to_thread(
                self.inputs.conversations.get_conversation, session_id
            )
            if (
                conversation is None
                or conversation.archived
                or conversation.project_id != project.id
            ):
                continue
            # Only the first live candidate gets the turn; if nothing will drain it,
            # the router answers instead of another worker.
            stable_id = hashlib.sha256(f"{event['id']}:{session_id}".encode()).hexdigest()[:32]
            return await self.deliver_to_session(
                app, project, session_id, stable_id=stable_id, text=text
            )
        return False

    async def _real_receiver(self, session_id: str, receivers: set[str]) -> str | None:
        """The session a comment meant for *session_id* should reach, or ``None`` to skip it.

        A fork or side chat a person made of the Lead or of a role acts as that session,
        but it is a private copy, so the comment goes to the real one. Otherwise only the
        Lead, a role's own session or a session linked to the ticket may answer.

        :param receivers: The Lead's sessions, the roles' sessions and the linked ones.
        """
        seen: set[str] = set()
        current = session_id
        while current not in seen and len(seen) < _COPY_CHAIN_MAX:
            seen.add(current)
            if current in receivers:
                return current
            conversation = await asyncio.to_thread(
                self.inputs.conversations.get_conversation, current
            )
            source = copy_source(conversation.labels) if conversation is not None else None
            if source is None:
                return None
            current = source
        return None

    async def _person_label(self, app: Any, event: dict[str, Any]) -> str | None:
        user_id = event.get("user_id")
        if not isinstance(user_id, str) or not user_id:
            return None
        return await asyncio.to_thread(
            person_label, getattr(app.state, "permission_store", None), user_id
        )

    async def _tell_merger(self, app: Any, project: Project, event: dict[str, Any]) -> None:
        """Wake the Merger when a person's sign-off unblocks a ticket's approved commit."""
        if not _adds_gate_label(event):
            return
        ticket = await asyncio.to_thread(
            self.tickets.get, project.id, event["ticket_id"], user_id=project.user_id
        )
        ticket = ticket.get("ticket", ticket)
        approved = next(
            (
                label.get("value")
                for label in ticket.get("labels") or []
                if label.get("key") == APPROVED_LABEL and label.get("value")
            ),
            None,
        )
        if approved is None:
            return
        merger = next(
            (
                identity
                for identity in await project_identities(app, project)
                if identity.name.casefold() == MERGER_NAME.casefold()
            ),
            None,
        )
        if merger is None or not merger.active_session_id:
            return
        stable_id = hashlib.sha256(f"{event['id']}:merger".encode()).hexdigest()[:32]
        await self.deliver_to_session(
            app,
            project,
            merger.active_session_id,
            stable_id=stable_id,
            text=ticket_gate_label_for_merger_message(
                project.id, {**event, "person": await self._person_label(app, event)}, approved
            ),
        )

    async def _deliver_project(
        self, app: Any, project_id: str, *, digest_due: bool
    ) -> DeliveryOutcome:
        """Deliver a project's pending updates; ``failed`` when nothing could take them.

        A router that is missing, archived or can't run now counts as failed rather than
        given up at once: the Lead's heal can replace it under a new session.
        """
        events = await asyncio.to_thread(self.tickets.project_pending_notifications, project_id)
        if not events:
            return "idle"
        project = None
        for user_id in dict.fromkeys(event["user_id"] for event in events):
            project = await asyncio.to_thread(self.projects.get, project_id, user_id=user_id)
            if project is not None:
                break
        if project is None:
            return "failed"
        setting = role_wake_digest(project.config)
        key = (current_workspace_id(), project.id)
        if setting is not None and setting.lead:
            self._lead_digest_seconds[key] = setting.seconds
        else:
            self._lead_digest_seconds.pop(key, None)
        for event in events:
            # Lets the turn name a shared member who acted, as distinct from the owner.
            event["project_owner"] = project.user_id
        # The roles are read once per delivery, not once per person's comment.
        identities = (
            await project_identities(app, project)
            if any(_routes_to_workers(event) for event in events)
            else None
        )
        remaining = []
        for event in events:
            if _routes_to_workers(event):
                await self._tell_merger(app, project, event)
            if _routes_to_workers(event) and await self._route_to_workers(
                app, project, event, identities
            ):
                # The orchestrator hears about it in a digest once a worker replies,
                # or urgently if none replies in time.
                await asyncio.to_thread(
                    self.tickets.mark_awaiting_worker, project.id, event["ticket_id"], event["id"]
                )
                continue
            remaining.append(event)
        if not remaining:
            return "delivered"
        if not digest_due and not any(event["urgent"] for event in remaining):
            return "idle"
        router_session = await router_session_id(app, project)
        if router_session is None:
            self._failed_router.pop(key, None)
            return "failed"
        stable_id = _batch_stable_id(remaining)
        if await self.inputs.has_waiting_automatic(
            router_session,
            "ticket_update",
            other_than=stable_id,
            sent_within_s=FOLD_WHILE_UNREAD_SECONDS,
        ):
            # The router hasn't read its last update yet: these stay on the board and
            # go out folded into one turn once it has, or once it has waited a while.
            return "idle"
        # A stable input ID derived from the batch means a crash after enqueue but
        # before marking cannot duplicate an agent turn.
        if await self.deliver_to_session(
            app,
            project,
            router_session,
            stable_id=stable_id,
            text=ticket_batch_message(
                project.id, remaining, worker_reply_seconds=self.worker_reply_seconds
            ),
            # The board holds everything in this turn, so it may expire.
            automatic="ticket_update",
        ):
            await asyncio.to_thread(
                self.tickets.mark_notified_many,
                project.id,
                [(event["ticket_id"], event["id"]) for event in remaining],
            )
            # Each event past the first rides in one turn instead of its own.
            for _ in remaining[1:]:
                session_queue_stats.record(router_session, "automatic", "merged")
            self._failed_router.pop(key, None)
            return "delivered"
        self._failed_router[key] = (router_session, project.user_id)
        return "failed"

    async def _router_changed(self, app: Any, key: tuple[Any, str]) -> bool:
        """Whether a project backing off now has a different router than the one that failed."""
        failed = self._failed_router.get(key)
        if failed is None:
            return False
        failed_session, owner = failed
        with workspace_scope(key[0]):
            project = await asyncio.to_thread(self.projects.get, key[1], user_id=owner)
            if project is None:
                return False
            current = await router_session_id(app, project, restore=False)
        return current is not None and current != failed_session

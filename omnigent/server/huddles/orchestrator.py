"""Server-side orchestration coordinator for Multi-AI Huddles."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import socket
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from omnigent.db.utils import now_epoch
from omnigent.entities import (
    DEFAULT_HUDDLE_MAX_ROUNDS,
    HUDDLE_DEFAULT_MODEL,
    Conversation,
    ConversationItem,
    HuddleMessageKind,
    HuddleMessageMeta,
    HuddleMode,
    HuddleParticipant,
    HuddleRole,
    HuddleState,
    MessageData,
    NewConversationItem,
    assign_indexed_display_names,
    competition_subdir_relative,
    sanitize_huddle_slug,
    validate_huddle_roster,
)
from omnigent.entities.huddle import huddle_lease_is_stale
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runtime import session_stream
from omnigent.server.feature_flags import Feature, FeatureFlags
from omnigent.server.huddles.executor import (
    HuddleTurnExecutor,
    HuddleTurnInterruptedError,
    ServerHuddleTurnExecutor,
    TurnOutcome,
)
from omnigent.server.huddles.protocol import (
    HUDDLE_PASS_TOKEN,
    compose_huddle_framework_instructions,
    format_huddle_turn_input,
    instructions_digest,
    is_pass_response,
    parse_verdict_response,
    select_relay_items,
)
from omnigent.stores.conversation_store import (
    HUDDLE_LABEL_KEY,
    HUDDLE_MODE_LABEL_KEY,
    HUDDLE_PARENT_ID_LABEL_KEY,
    ConversationStore,
)
from omnigent.stores.permission_store import PermissionStore

__all__ = [
    "HuddleCoordinator",
    "HuddleParticipantSpec",
    "HuddleTurnExecutor",
    "ServerHuddleTurnExecutor",
    "TurnOutcome",
]

_logger = logging.getLogger(__name__)

# The loop's owner renews its claim this often; a claim it stopped renewing
# is from a process that died, and the huddle reads as paused.
LOOP_HEARTBEAT_S = 15.0
# How often a running loop checks the feature flag (in memory, no I/O).
_FLAG_CHECK_S = 2.0
_ITEM_PAGE_SIZE = 500
_USAGE_TREE_LIMIT = 500
_USAGE_TOKEN_KEYS = ("input_tokens", "output_tokens")
_LIVE_TEXT_MAX_CHARS = 200_000
_CONCLUDED_STATUSES = frozenset({"converged", "verdict_reached"})


class _LoopStoppedError(Exception):
    """The huddle is no longer this process's to drive (paused, taken over, or gone)."""


@dataclass(frozen=True)
class HuddleParticipantSpec:
    """One roster entry of a create or config request, already validated by the route."""

    harness: str
    model: str
    agent_id: str
    id: str | None = None
    display_name: str | None = None
    role: HuddleRole = "participant"
    stance: str | None = None


@dataclass(frozen=True)
class _TurnResult:
    """What one participant's turn produced, before it is recorded."""

    participant_id: str
    kind: HuddleMessageKind | str
    text: str
    child_item_id: str | None = None
    relay_cursor: int | None = None
    instructions_digest: str | None = None
    # The reply is already on the timeline; only the huddle's progress is owed.
    recorded: bool = False


def _new_participant_id() -> str:
    return f"p_{uuid.uuid4().hex[:8]}"


def _release_loop(state: HuddleState) -> None:
    state.loop_owner = None
    state.loop_heartbeat_at = None


def _drop_deleted(state: HuddleState, live_child_ids: set[str]) -> None:
    """Forget participants whose session was deleted; their turns stay on the timeline."""
    state.participants = [
        participant
        for participant in state.participants
        if not participant.child_session_id or participant.child_session_id in live_child_ids
    ]
    kept_ids = {participant.id for participant in state.participants}
    state.pending_participant_ids = [
        pid for pid in state.pending_participant_ids if pid in kept_ids
    ]
    if state.winner_participant_id not in kept_ids:
        state.winner_participant_id = None


class HuddleCoordinator:
    """Manages huddle lifecycle, live loops, pause/cancel, and N=1 Forum dissolution."""

    def __init__(
        self,
        *,
        conversation_store: ConversationStore,
        permission_store: PermissionStore | None,
        feature_flags_getter: Callable[[], FeatureFlags],
        executor: HuddleTurnExecutor,
        delete_session_tree: Callable[[str], Awaitable[None]] | None = None,
    ) -> None:
        """
        :param delete_session_tree: Deletes a session and its children with
            runner, file and relay cleanup; the store-only delete is used
            when omitted (tests).
        """
        self._conversations = conversation_store
        self._permissions = permission_store
        self._feature_flags_getter = feature_flags_getter
        self._executor = executor
        self._delete_session_tree = delete_session_tree
        self._owner_id = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self._tasks: dict[str, asyncio.Task[None]] = {}
        self._starting: set[str] = set()
        self._config_locks: dict[str, asyncio.Lock] = {}
        self._background: set[asyncio.Task[None]] = set()
        # Text of the turns in flight, per huddle and participant, so a page
        # that opens (or re-reads) mid-turn shows what was streamed so far.
        self._live_text: dict[str, dict[str, dict[str, Any]]] = {}
        # Participants whose turn is blocked on a user approval or question.
        self._awaiting_input: dict[str, set[str]] = {}

    # ── Small helpers ────────────────────────────────────────────────

    def _is_enabled(self) -> bool:
        try:
            return self._feature_flags_getter().enabled(Feature.HUDDLES)
        except Exception:  # noqa: BLE001 - fail closed on dynamic flag error
            return False

    def is_running_in_memory(self, huddle_id: str) -> bool:
        if huddle_id in self._starting:
            return True
        task = self._tasks.get(huddle_id)
        return task is not None and not task.done()

    def _spawn(self, coroutine: Awaitable[None]) -> None:
        task = asyncio.ensure_future(coroutine)
        self._background.add(task)
        task.add_done_callback(self._background.discard)

    def _client_view(self, huddle_id: str, state: HuddleState) -> dict[str, Any]:
        view = state.model_dump(mode="json")
        view["awaiting_input_participant_ids"] = sorted(self._awaiting_input.get(huddle_id, ()))
        return view

    def _publish_state(self, huddle_id: str, state: HuddleState) -> None:
        session_stream.publish(
            huddle_id,
            {
                "type": "session.huddle.updated",
                "conversation_id": huddle_id,
                "huddle": self._client_view(huddle_id, state),
            },
        )

    def _publish_delta(
        self, huddle_id: str, participant_id: str, round_number: int, delta: str
    ) -> None:
        entry = self._live_text.setdefault(huddle_id, {}).setdefault(
            participant_id, {"round": round_number, "text": ""}
        )
        if entry["round"] != round_number:
            entry.update(round=round_number, text="")
        entry["text"] = (entry["text"] + delta)[-_LIVE_TEXT_MAX_CHARS:]
        session_stream.publish(
            huddle_id,
            {
                "type": "session.huddle.delta",
                "conversation_id": huddle_id,
                "participant_id": participant_id,
                "round": round_number,
                "delta": delta,
            },
        )

    def _clear_live_text(self, huddle_id: str, participant_id: str | None = None) -> None:
        if participant_id is None:
            self._live_text.pop(huddle_id, None)
            return
        entries = self._live_text.get(huddle_id)
        if entries is not None:
            entries.pop(participant_id, None)
            if not entries:
                del self._live_text[huddle_id]

    def _stale_running(self, huddle_id: str, state: HuddleState, now: int) -> bool:
        """Whether *state* says running but nothing is driving it any more."""
        if state.status != "running":
            return False
        if state.loop_owner == self._owner_id:
            return not self.is_running_in_memory(huddle_id)
        return huddle_lease_is_stale(state.loop_owner, state.loop_heartbeat_at, now)

    async def _update(
        self,
        huddle_id: str,
        change: Callable[[HuddleState], bool | None],
        *,
        fenced: bool = False,
    ) -> HuddleState:
        """
        Apply *change* to the stored state atomically and announce the result.

        :param change: Mutates the state; returning ``False`` means it found
            nothing to change, and nothing is written or announced.
        :param fenced: Refuse (``_LoopStoppedError``) unless the huddle is
            running and this process holds its loop, so a paused or taken-over
            huddle is never written back to running.
        """
        written = False

        def apply(raw: dict[str, Any] | None) -> dict[str, Any] | None:
            if raw is None:
                raise _LoopStoppedError
            state = HuddleState.model_validate(raw)
            if fenced and (state.status != "running" or state.loop_owner != self._owner_id):
                raise _LoopStoppedError
            nonlocal written
            if change(state) is False:
                return None
            written = True
            state.revision += 1
            return state.model_dump(mode="json")

        try:
            stored = await asyncio.to_thread(
                self._conversations.update_huddle_state, huddle_id, apply
            )
        except _LoopStoppedError:
            if fenced:
                raise
            raise OmnigentError("Session is not a Huddle", code=ErrorCode.NOT_FOUND) from None
        if stored is None:
            raise OmnigentError("Huddle session not found", code=ErrorCode.NOT_FOUND)
        state = HuddleState.model_validate(stored)
        if written:
            self._publish_state(huddle_id, state)
        return state

    async def _load(self, huddle_id: str) -> tuple[Conversation, HuddleState]:
        conv = await asyncio.to_thread(self._conversations.get_conversation, huddle_id)
        if conv is None:
            raise OmnigentError("Huddle session not found", code=ErrorCode.NOT_FOUND)
        if (conv.labels or {}).get(HUDDLE_LABEL_KEY) != "1":
            raise OmnigentError("Session is not a Huddle", code=ErrorCode.INVALID_INPUT)
        if conv.huddle_state is None:
            raise OmnigentError(
                "This huddle was saved by a newer version of the server and cannot be "
                "changed from this one",
                code=ErrorCode.CONFLICT,
            )
        return conv, HuddleState.model_validate(conv.huddle_state)

    async def _live_child_ids(self, huddle_id: str) -> set[str]:
        child_map = await asyncio.to_thread(
            self._conversations.list_child_conversation_ids_by_parent, [huddle_id]
        )
        return set(child_map.get(huddle_id, []))

    async def _list_all_items(self, conversation_id: str) -> list[ConversationItem]:
        """The complete timeline, so a list index is a stable relay position."""
        items: list[ConversationItem] = []
        cursor: str | None = None
        while True:
            page = await asyncio.to_thread(
                self._conversations.list_items,
                conversation_id,
                limit=_ITEM_PAGE_SIZE,
                after=cursor,
                order="asc",
            )
            items.extend(page.data)
            if not page.has_more or not page.data:
                return items
            cursor = page.data[-1].id

    async def _delete_tree(self, session_id: str) -> None:
        if self._delete_session_tree is not None:
            await self._delete_session_tree(session_id)
        else:
            await self._conversations.delete_conversation(session_id)

    def participant_turn_ended(
        self, child_session_id: str, outcome: str, output: str | None
    ) -> None:
        """Pass a participant's confirmed turn end to the executor waiting on it."""
        notify = getattr(self._executor, "turn_ended", None)
        if notify is not None:
            notify(child_session_id, outcome, output)

    # ── Read side ─────────────────────────────────────────────────────

    async def snapshot_view(self, conv: Conversation) -> dict[str, Any] | None:
        """
        The huddle state to show for *conv*, with per-participant usage.

        Nothing is written: a huddle whose loop died is shown as paused and a
        participant whose session was deleted is left out, and the next
        action on the huddle stores both.
        """
        if conv.huddle_state is None:
            return None
        state = HuddleState.model_validate(conv.huddle_state)
        if self._stale_running(conv.id, state, now_epoch()):
            self._mark_paused(state)
        _drop_deleted(state, await self._live_child_ids(conv.id))

        view = self._client_view(conv.id, state)
        view["usage"] = await self._usage_view(conv.id, state)
        view["live_text"] = {
            participant_id: dict(entry)
            for participant_id, entry in self._live_text.get(conv.id, {}).items()
        }
        return view

    async def _usage_view(self, huddle_id: str, state: HuddleState) -> dict[str, Any]:
        """Token and cost totals per participant (its session and anything it spawned)."""
        from omnigent.server.routes._sessions.helpers import _priced_cost_for_display

        tree = await asyncio.to_thread(
            self._conversations.list_spawn_tree_usage, huddle_id, limit=_USAGE_TREE_LIMIT
        )
        parent_of = {member.id: member.parent_conversation_id for member in tree.data}
        participant_of_child = {
            participant.child_session_id: participant.id
            for participant in state.participants
            if participant.child_session_id
        }

        def owning_participant(session_id: str) -> str | None:
            seen: set[str] = set()
            current: str | None = session_id
            while current is not None and current not in seen:
                if current in participant_of_child:
                    return participant_of_child[current]
                seen.add(current)
                current = parent_of.get(current)
            return None

        def empty_bucket() -> dict[str, Any]:
            return {"input_tokens": 0, "output_tokens": 0, "total_cost_usd": None}

        # The total also counts sessions retired by a model or harness swap.
        total = empty_bucket()
        by_participant: dict[str, dict[str, Any]] = {}
        for member in tree.data:
            if member.id == huddle_id:
                continue
            participant_id = owning_participant(member.id)
            buckets = [total]
            if participant_id is not None:
                buckets.append(by_participant.setdefault(participant_id, empty_bucket()))
            cost = _priced_cost_for_display(member.session_usage)
            for bucket in buckets:
                for key in _USAGE_TOKEN_KEYS:
                    value = member.session_usage.get(key)
                    if isinstance(value, (int, float)):
                        bucket[key] += int(value)
                if cost is not None:
                    bucket["total_cost_usd"] = (bucket["total_cost_usd"] or 0.0) + cost
        return {**total, "by_participant": by_participant, "truncated": tree.has_more}

    # ── Creation ──────────────────────────────────────────────────────

    async def _create_child_session(
        self,
        *,
        parent: Conversation,
        participant: HuddleParticipant,
        mode: HuddleMode,
    ) -> str:
        """Create the participant's session (and its Competition directory)."""
        workspace = parent.workspace
        if mode == "competition" and participant.workspace_subdir:
            if not parent.workspace:
                raise OmnigentError(
                    "Competition needs a workspace directory for the competitors' subdirectories",
                    code=ErrorCode.INVALID_INPUT,
                )
            workspace = await self._executor.prepare_directory(
                parent.host_id,
                os.path.join(
                    parent.workspace,
                    competition_subdir_relative(parent.id, participant.workspace_subdir),
                ),
            )
        # git_branch stays on the parent only: a participant's delete must
        # never remove the worktree the whole huddle shares.
        child = await asyncio.to_thread(
            self._conversations.create_conversation,
            title=participant.display_name,
            parent_conversation_id=parent.id,
            agent_id=participant.agent_id or parent.agent_id,
            host_id=parent.host_id,
            workspace=workspace,
            project_id=parent.project_id,
            harness_override=participant.harness,
            model_override=(
                None if participant.model == HUDDLE_DEFAULT_MODEL else participant.model
            ),
            labels={HUDDLE_PARENT_ID_LABEL_KEY: parent.id},
        )
        return child.id

    async def _ensure_child_sessions(self, huddle_id: str) -> HuddleState:
        """Give each active participant that lacks one its session; safe to repeat."""
        conv, state = await self._load(huddle_id)
        waiting = [p for p in state.active_participants() if not p.child_session_id]
        if not waiting:
            return state
        # A session made by an earlier attempt that died before noting it is reused.
        noted = {participant.child_session_id for participant in state.participants}
        strays = await asyncio.to_thread(
            self._conversations.get_conversations,
            sorted(await self._live_child_ids(huddle_id) - noted),
        )
        stray_by_title = {child.title: child.id for child in strays.values()}
        for participant in waiting:
            child_id = stray_by_title.get(
                participant.display_name
            ) or await self._create_child_session(
                parent=conv, participant=participant, mode=state.mode
            )

            def attach(
                current: HuddleState,
                participant_id: str = participant.id,
                child_id: str = child_id,
            ) -> bool:
                target = current.participant_by_id(participant_id)
                if target is not None:
                    target.child_session_id = child_id
                return target is not None

            state = await self._update(huddle_id, attach)
        return state

    async def create_huddle(
        self,
        *,
        mode: HuddleMode,
        prompt: str,
        participants: list[HuddleParticipantSpec],
        max_rounds: int = DEFAULT_HUDDLE_MAX_ROUNDS,
        title: str | None = None,
        host_id: str | None = None,
        workspace: str | None = None,
        git_branch: str | None = None,
        project_id: str | None = None,
        labels: dict[str, str] | None = None,
        owner_user_id: str | None = None,
    ) -> tuple[Conversation, HuddleState]:
        """
        Create the parent Huddle and its participant sessions, then start Round 1.

        Nothing is left behind when any step fails.
        """
        cleaned_prompt = prompt.strip()
        if not cleaned_prompt:
            raise OmnigentError("Opening prompt must not be empty", code=ErrorCode.INVALID_INPUT)
        if not participants:
            raise OmnigentError(
                "A huddle needs at least one participant", code=ErrorCode.INVALID_INPUT
            )
        if mode == "competition" and not workspace:
            raise OmnigentError(
                "Competition needs a workspace directory for the competitors' subdirectories",
                code=ErrorCode.INVALID_INPUT,
            )

        try:
            display_names = assign_indexed_display_names(
                [(spec.harness, spec.model, spec.display_name) for spec in participants]
            )
            used_slugs: set[str] = set()
            roster: list[HuddleParticipant] = []
            for order, (spec, display_name) in enumerate(
                zip(participants, display_names, strict=True)
            ):
                slug: str | None = None
                if mode == "competition":
                    slug = sanitize_huddle_slug(display_name, used_slugs)
                    used_slugs.add(slug)
                roster.append(
                    HuddleParticipant(
                        id=_new_participant_id(),
                        agent_id=spec.agent_id,
                        display_name=display_name,
                        harness=spec.harness,
                        model=spec.model,
                        order=order,
                        role=spec.role,
                        stance=spec.stance,
                        workspace_subdir=slug,
                    )
                )
            validate_huddle_roster(mode, roster, allow_single_forum=False)
            state = HuddleState(mode=mode, status="running", max_rounds=max_rounds)
        except ValueError as exc:
            raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc

        parent = await asyncio.to_thread(
            self._conversations.create_conversation,
            title=(title or "").strip() or cleaned_prompt[:80],
            agent_id=participants[0].agent_id,
            host_id=host_id,
            workspace=workspace,
            git_branch=git_branch,
            project_id=project_id,
            labels=labels,
        )
        self._starting.add(parent.id)
        try:
            if self._permissions is not None and owner_user_id is not None:
                from omnigent.server.auth import LEVEL_OWNER

                await asyncio.to_thread(self._permissions.ensure_user, owner_user_id)
                await asyncio.to_thread(
                    self._permissions.grant, owner_user_id, parent.id, LEVEL_OWNER
                )
            state.participants = roster
            state.loop_owner = self._owner_id
            state.loop_heartbeat_at = now_epoch()
            # State before the sessions, labels after the state: a create that
            # dies half-way leaves a huddle Resume can finish or a plain
            # session, never a labelled huddle with nothing behind it.
            await asyncio.to_thread(
                self._conversations.set_huddle_state, parent.id, state.model_dump(mode="json")
            )
            await asyncio.to_thread(
                self._conversations.set_labels,
                parent.id,
                {HUDDLE_LABEL_KEY: "1", HUDDLE_MODE_LABEL_KEY: mode},
            )
            await self._append_user_message(parent.id, cleaned_prompt, owner_user_id)
            state = await self._ensure_child_sessions(parent.id)
            self._start_loop_task(parent.id, acting_user_id=owner_user_id)
        except BaseException:
            with contextlib.suppress(Exception):
                await asyncio.shield(self._delete_tree(parent.id))
            raise
        finally:
            self._starting.discard(parent.id)

        refreshed = await asyncio.to_thread(self._conversations.get_conversation, parent.id)
        return (refreshed or parent), state

    # ── User actions ──────────────────────────────────────────────────

    async def _claim_and_start(
        self,
        huddle_id: str,
        prepare: Callable[[HuddleState], None],
        *,
        acting_user_id: str | None,
        return_if_running: bool = False,
        before_start: Callable[[], Awaitable[Any]] | None = None,
    ) -> HuddleState:
        """
        Take the loop for this process and start it, unless one is already alive.

        *prepare* validates the transition and adjusts the state; it runs
        under the row lock, so two concurrent claims cannot both win.
        *before_start* runs between the claim and the loop's first turn.
        """
        already_running = False
        # The state is read before the sessions, so an agent added in between
        # shows as a newer revision and is never taken for a deleted one.
        _, read = await self._load(huddle_id)
        live_child_ids = await self._live_child_ids(huddle_id)

        def claim(state: HuddleState) -> None:
            nonlocal already_running
            if state.status == "dissolving":
                raise OmnigentError(
                    "This forum is being turned into a regular session; save its agents "
                    "again to finish",
                    code=ErrorCode.CONFLICT,
                )
            if state.revision == read.revision:
                _drop_deleted(state, live_child_ids)
            now = now_epoch()
            if self._stale_running(huddle_id, state, now):
                state.status = "paused"
                _release_loop(state)
            if state.status == "running":
                already_running = True
                if return_if_running:
                    return
                raise OmnigentError(
                    "Pause the huddle before sending a follow-up message",
                    code=ErrorCode.CONFLICT,
                )
            prepare(state)
            state.status = "running"
            state.last_error = None
            state.loop_owner = self._owner_id
            state.loop_heartbeat_at = now

        # Held until the task exists, so the claim never looks abandoned.
        self._starting.add(huddle_id)
        try:
            state = await self._update(huddle_id, claim)
            if already_running:
                return state
            try:
                if before_start is not None:
                    await before_start()
                await self._ensure_child_sessions(huddle_id)
            except BaseException:
                with contextlib.suppress(Exception):
                    await self._update(huddle_id, self._mark_paused, fenced=True)
                raise
            self._start_loop_task(huddle_id, acting_user_id=acting_user_id)
            return state
        finally:
            self._starting.discard(huddle_id)

    async def post_user_message(
        self,
        huddle_id: str,
        prompt: str,
        *,
        acting_user_id: str | None = None,
    ) -> HuddleState:
        """Append a user follow-up (when not running) and start a fresh run of rounds."""
        cleaned = prompt.strip()
        if not cleaned:
            raise OmnigentError("Message must not be empty", code=ErrorCode.INVALID_INPUT)

        def start_new_run(state: HuddleState) -> None:
            state.run_start_round = state.current_round
            state.pending_participant_ids = []
            state.verdict_requested = False
            for participant in state.participants:
                participant.passed = False

        # Claimed before the message is appended, so a concurrent sender is
        # refused instead of interleaving a second message.
        return await self._claim_and_start(
            huddle_id,
            start_new_run,
            acting_user_id=acting_user_id,
            before_start=lambda: self._append_user_message(huddle_id, cleaned, acting_user_id),
        )

    @staticmethod
    def _mark_paused(state: HuddleState) -> None:
        state.status = "paused"
        _release_loop(state)

    async def pause(
        self,
        huddle_id: str,
        *,
        acting_user_id: str | None = None,
    ) -> HuddleState:
        """Stop scheduling, cancel the turns in flight, and leave the huddle paused."""
        await self._load(huddle_id)
        active_ids: list[str] = []

        def mark(state: HuddleState) -> None:
            active_ids[:] = state.speaking_participant_ids()
            if state.status == "running":
                state.status = "paused"
            _release_loop(state)

        # Persist first: the loop refuses to write once the huddle is paused,
        # wherever it runs.
        state = await self._update(huddle_id, mark)
        await self._cancel_local_loop(huddle_id)
        await self._interrupt_participants(state, active_ids, acting_user_id=acting_user_id)
        return state

    async def _cancel_local_loop(self, huddle_id: str) -> None:
        task = self._tasks.pop(huddle_id, None)
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task

    async def _interrupt_participants(
        self,
        state: HuddleState,
        participant_ids: list[str],
        *,
        acting_user_id: str | None,
    ) -> None:
        child_ids = [
            participant.child_session_id
            for participant_id in participant_ids
            if (participant := state.participant_by_id(participant_id)) is not None
            and participant.child_session_id
        ]
        if child_ids:
            await asyncio.gather(
                *(
                    self._executor.cancel_turn(child_id, acting_user_id=acting_user_id)
                    for child_id in child_ids
                ),
                return_exceptions=True,
            )

    async def resume(
        self,
        huddle_id: str,
        *,
        acting_user_id: str | None = None,
    ) -> HuddleState:
        """Continue a paused or failed huddle from the turn it stopped at."""

        def check(state: HuddleState) -> None:
            if state.status in _CONCLUDED_STATUSES:
                raise OmnigentError(
                    f"Cannot resume a huddle that is {state.status.replace('_', ' ')}; "
                    "send a follow-up message instead",
                    code=ErrorCode.CONFLICT,
                )
            if (
                not state.pending_participant_ids
                and not state.verdict_requested
                and state.rounds_used_in_run() >= state.max_rounds
            ):
                raise OmnigentError(
                    "This run has used all its rounds; send a follow-up message to continue",
                    code=ErrorCode.CONFLICT,
                )

        return await self._claim_and_start(
            huddle_id, check, acting_user_id=acting_user_id, return_if_running=True
        )

    async def call_verdict(
        self,
        huddle_id: str,
        *,
        acting_user_id: str | None = None,
    ) -> HuddleState:
        """Debate-only: stop the debaters and have the Judge deliver the Final Verdict."""
        _, state = await self._load(huddle_id)
        if state.mode != "debate":
            raise OmnigentError(
                "Call Verdict is only available in Debate huddles",
                code=ErrorCode.INVALID_INPUT,
            )
        if state.status == "running":
            await self.pause(huddle_id, acting_user_id=acting_user_id)

        def request_verdict(current: HuddleState) -> None:
            if current.status == "verdict_reached":
                raise OmnigentError(
                    "The Judge already delivered a verdict; send a follow-up message "
                    "to continue the debate",
                    code=ErrorCode.CONFLICT,
                )
            if not any(p.role == "judge" for p in current.active_participants()):
                raise OmnigentError("Debate has no active Judge", code=ErrorCode.CONFLICT)
            current.verdict_requested = True
            current.pending_participant_ids = []

        return await self._claim_and_start(
            huddle_id, request_verdict, acting_user_id=acting_user_id
        )

    async def pick_winner(self, huddle_id: str, participant_id: str) -> dict[str, str]:
        """Competition-only: record the winner and return its session to continue in."""
        await self._load(huddle_id)
        live_child_ids = await self._live_child_ids(huddle_id)
        child_session_id: list[str] = []

        def choose(state: HuddleState) -> None:
            if state.mode != "competition":
                raise OmnigentError(
                    "Pick winner is only available in Competition huddles",
                    code=ErrorCode.INVALID_INPUT,
                )
            if state.status == "running" and not self._stale_running(
                huddle_id, state, now_epoch()
            ):
                raise OmnigentError(
                    "Pause the competition before picking a winner", code=ErrorCode.CONFLICT
                )
            if state.current_round < 1:
                raise OmnigentError(
                    "Pick a winner after at least one round", code=ErrorCode.CONFLICT
                )
            participant = state.participant_by_id(participant_id)
            if (
                participant is None
                or not participant.active
                or participant.child_session_id not in live_child_ids
            ):
                raise OmnigentError("Participant not found", code=ErrorCode.NOT_FOUND)
            state.winner_participant_id = participant.id
            child_session_id.append(participant.child_session_id or "")

        await self._update(huddle_id, choose)
        return {"winner_participant_id": participant_id, "child_session_id": child_session_id[0]}

    async def set_participant_paused(
        self,
        huddle_id: str,
        participant_id: str,
        paused: bool,
        *,
        acting_user_id: str | None = None,
    ) -> HuddleState:
        """
        Have one agent sit out the rounds, or rejoin them.

        Works while the huddle runs: an agent paused mid-turn has that turn
        cancelled and the round goes on without it; a resumed agent joins at
        the next round.
        """
        await self._load(huddle_id)
        interrupted: list[str] = []

        def change(state: HuddleState) -> bool:
            participant = state.participant_by_id(participant_id)
            if participant is None or not participant.active:
                raise OmnigentError("Participant not found", code=ErrorCode.NOT_FOUND)
            if participant.role == "judge":
                raise OmnigentError(
                    "A Debate needs its Judge; pause the huddle instead",
                    code=ErrorCode.INVALID_INPUT,
                )
            if participant.paused == paused:
                return False
            taking_part = state.active_participants()
            if paused and state.mode == "debate":
                if sum(p.role == "debater" for p in taking_part) <= 2:
                    raise OmnigentError(
                        "A Debate needs at least 2 debaters taking part; pause the huddle instead",
                        code=ErrorCode.CONFLICT,
                    )
            elif paused and len(taking_part) <= 1:
                raise OmnigentError(
                    "This is the last agent taking part; pause the huddle instead",
                    code=ErrorCode.CONFLICT,
                )
            if paused and participant.id in state.speaking_participant_ids():
                interrupted.append(participant.id)
            participant.paused = paused
            participant.passed = False
            state.pending_participant_ids = [
                pid for pid in state.pending_participant_ids if pid != participant.id
            ]
            return True

        state = await self._update(huddle_id, change)
        await self._interrupt_participants(state, interrupted, acting_user_id=acting_user_id)
        return state

    # ── Roster and settings edits ─────────────────────────────────────

    async def update_config(
        self,
        huddle_id: str,
        *,
        max_rounds: int | None = None,
        participants: list[HuddleParticipantSpec] | None = None,
        acting_user_id: str | None = None,  # noqa: ARG002 - kept for audit parity with peers
    ) -> dict[str, Any]:
        """
        Update roster, stances, models or max_rounds while paused or concluded.

        The whole edit is validated before anything is created or renamed, and
        what it created is removed again if it cannot be saved. A Forum
        reduced to one existing participant is dissolved into a regular
        session: ``{"dissolved": True, "session_id": survivor_id}``.
        """
        lock = self._config_locks.setdefault(huddle_id, asyncio.Lock())
        async with lock:
            return await self._update_config_locked(huddle_id, max_rounds, participants)

    async def _update_config_locked(
        self,
        huddle_id: str,
        max_rounds: int | None,
        patch: list[HuddleParticipantSpec] | None,
    ) -> dict[str, Any]:
        conv, state = await self._load(huddle_id)
        if state.status == "dissolving":
            # A dissolution that was interrupted is finished, whatever was asked.
            return await self._dissolve_forum_to_survivor(conv.id, state.survivor_session_id)
        if state.status == "running" and not self._stale_running(huddle_id, state, now_epoch()):
            raise OmnigentError(
                "Pause the huddle before editing its agents or settings",
                code=ErrorCode.CONFLICT,
            )
        read_revision = state.revision
        _drop_deleted(state, await self._live_child_ids(huddle_id))

        # ── Plan: no side effects below until the roster is known to be valid.
        roster = [participant.model_copy(deep=True) for participant in state.participants]
        by_id = {participant.id: participant for participant in roster}
        renamed: list[tuple[str, str, str]] = []  # (child_session_id, old_title, new_title)
        needs_child: list[HuddleParticipant] = []
        replaced_children: list[tuple[str, str]] = []  # (old child_session_id, display name)

        if patch is not None:
            # Names of sessions that still exist under the parent, kept or not.
            taken_names = [p.display_name for p in roster]
            used_slugs = {p.workspace_subdir for p in roster if p.workspace_subdir}
            kept_ids: set[str] = set()
            for order, entry in enumerate(patch):
                existing = by_id.get(entry.id) if entry.id else None
                if entry.id and existing is None:
                    raise OmnigentError(
                        "One of these agents is no longer part of the huddle (its session "
                        "was deleted); reload and try again",
                        code=ErrorCode.INVALID_INPUT,
                    )
                if existing is not None:
                    new_name = (entry.display_name or "").strip() or existing.display_name
                    if new_name != existing.display_name and existing.child_session_id:
                        renamed.append(
                            (existing.child_session_id, existing.display_name, new_name)
                        )
                    existing.display_name = new_name
                    existing.order = order
                    existing.active = True
                    if state.mode == "debate" and existing.role == "debater":
                        existing.stance = (entry.stance or "").strip() or None
                    if (entry.harness, entry.model) != (existing.harness, existing.model):
                        # A different harness or model starts from a fresh session
                        # that is briefed on the discussion at its next turn.
                        if existing.child_session_id:
                            replaced_children.append(
                                (existing.child_session_id, existing.display_name)
                            )
                        existing.harness = entry.harness
                        existing.model = entry.model
                        existing.agent_id = entry.agent_id
                        existing.child_session_id = None
                        existing.last_relayed_item_position = -1
                        existing.instructions_digest = None
                        needs_child.append(existing)
                    kept_ids.add(existing.id)
                    continue

                requested = (entry.display_name or "").strip()
                try:
                    display_name = (
                        requested
                        or assign_indexed_display_names(
                            [("", "", name) for name in dict.fromkeys(taken_names)]
                            + [(entry.harness, entry.model, None)]
                        )[-1]
                    )
                except ValueError as exc:
                    raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
                taken_names.append(display_name)
                slug: str | None = None
                if state.mode == "competition":
                    slug = sanitize_huddle_slug(display_name, used_slugs)
                    used_slugs.add(slug)
                added = HuddleParticipant(
                    id=_new_participant_id(),
                    agent_id=entry.agent_id,
                    display_name=display_name,
                    harness=entry.harness,
                    model=entry.model,
                    order=order,
                    # A Debate has one Judge from the start; whoever joins debates.
                    role="debater" if state.mode == "debate" else "participant",
                    stance=entry.stance if state.mode == "debate" else None,
                    workspace_subdir=slug,
                )
                roster.append(added)
                needs_child.append(added)
                kept_ids.add(added.id)

            for participant in roster:
                if participant.id not in kept_ids:
                    participant.active = False
                    participant.paused = False

            try:
                validate_huddle_roster(state.mode, roster, allow_single_forum=True)
                # A removed participant's session keeps its name under the parent.
                active_names = {p.display_name.lower() for p in roster if p.active}
                for participant in roster:
                    if not participant.active and participant.display_name.lower() in active_names:
                        raise ValueError(
                            f"{participant.display_name!r} is still the name of a removed "
                            "agent's session; choose a different name"
                        )
                HuddleState.model_validate(
                    {**state.model_dump(), "participants": [p.model_dump() for p in roster]}
                )
            except ValueError as exc:
                raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc

            survivors = [p for p in roster if p.active]
            if state.mode == "forum" and len(survivors) == 1:
                survivor_session_id = survivors[0].child_session_id
                if any(survivors[0] is p for p in needs_child) or not survivor_session_id:
                    raise OmnigentError(
                        "Keep one of the existing agents, unchanged, to continue as a "
                        "regular session",
                        code=ErrorCode.INVALID_INPUT,
                    )

                def claim_dissolve(current: HuddleState) -> None:
                    self._require_unchanged(huddle_id, current, read_revision)
                    current.status = "dissolving"
                    current.survivor_session_id = survivor_session_id
                    _release_loop(current)

                # Claimed first: no round can start on sessions being detached,
                # and a dissolution that is interrupted can be finished later.
                await self._update(huddle_id, claim_dissolve)
                return await self._dissolve_forum_to_survivor(conv.id, survivor_session_id)

        # ── Apply: undo what was created or renamed if the save does not land.
        created_children: list[str] = []
        applied_renames: list[tuple[str, str]] = []
        try:
            for child_id, name in replaced_children:
                retired = f"{name} · replaced {child_id[-6:]}"
                await asyncio.to_thread(
                    self._conversations.update_conversation, child_id, title=retired
                )
                applied_renames.append((child_id, name))
            for child_id, old_title, new_title in renamed:
                await asyncio.to_thread(
                    self._conversations.update_conversation, child_id, title=new_title
                )
                applied_renames.append((child_id, old_title))
            for participant in needs_child:
                participant.child_session_id = await self._create_child_session(
                    parent=conv, participant=participant, mode=state.mode
                )
                created_children.append(participant.child_session_id)

            def save(current: HuddleState) -> None:
                self._require_unchanged(huddle_id, current, read_revision)
                if self._stale_running(huddle_id, current, now_epoch()):
                    current.status = "paused"
                    _release_loop(current)
                if max_rounds is not None:
                    current.max_rounds = max_rounds
                if patch is not None:
                    current.participants = roster
                    active_ids = {p.id for p in roster if p.active}
                    current.pending_participant_ids = [
                        pid for pid in current.pending_participant_ids if pid in active_ids
                    ]

            saved = await self._update(huddle_id, save)
        except BaseException:
            for child_id in created_children:
                with contextlib.suppress(Exception):
                    await asyncio.shield(self._delete_tree(child_id))
            for child_id, old_title in reversed(applied_renames):
                with contextlib.suppress(Exception):
                    await asyncio.to_thread(
                        self._conversations.update_conversation, child_id, title=old_title
                    )
            raise
        return {"dissolved": False, "huddle": saved.model_dump(mode="json")}

    def _require_unchanged(self, huddle_id: str, current: HuddleState, read_revision: int) -> None:
        if current.revision != read_revision or (
            current.status == "running"
            and not self._stale_running(huddle_id, current, now_epoch())
        ):
            raise OmnigentError(
                "The huddle changed while it was being edited; try again",
                code=ErrorCode.CONFLICT,
            )

    async def _dissolve_forum_to_survivor(
        self, parent_id: str, survivor_id: str | None
    ) -> dict[str, Any]:
        """
        Promote the last Forum participant into a standalone regular session and delete P.

        Every step can be repeated, so an interrupted dissolution is finished
        by running it again.
        """
        if survivor_id is None:
            raise OmnigentError("Huddle has no survivor to keep", code=ErrorCode.INTERNAL_ERROR)
        # Step 1a: Copy explicit permission grants before detaching survivor from parent.
        if self._permissions is not None:
            cursor: str | None = None
            while True:
                parent_grants, cursor = await asyncio.to_thread(
                    self._permissions.list_for_session,
                    parent_id,
                    limit=100,
                    after_user_id=cursor,
                )
                for grant in parent_grants:
                    await asyncio.to_thread(
                        self._permissions.grant_if_absent,
                        grant.user_id,
                        survivor_id,
                        grant.level,
                    )
                if cursor is None:
                    break

        # Step 1b: Promote metadata row (kind=default, project_id, strip reserved huddle state).
        promoted_meta = await asyncio.to_thread(
            self._conversations.promote_huddle_survivor_metadata,
            parent_id,
            survivor_id,
        )
        if not promoted_meta:
            raise OmnigentError(
                "Failed to promote survivor metadata", code=ErrorCode.INTERNAL_ERROR
            )

        # Step 2: Detach survivor in AP DB and strip huddle labels.
        promoted_conv = await asyncio.to_thread(
            self._conversations.promote_huddle_survivor_conversation,
            parent_id,
            survivor_id,
        )
        if not promoted_conv:
            raise OmnigentError(
                "Failed to promote survivor conversation", code=ErrorCode.INTERNAL_ERROR
            )

        # Step 3: Delete the wrapper and the removed peers, stopping their
        # runners and removing their files (the survivor is already detached).
        await self._cancel_local_loop(parent_id)
        await self._delete_tree(parent_id)
        self._config_locks.pop(parent_id, None)
        return {"dissolved": True, "session_id": survivor_id}

    async def stop_for_delete(self, huddle_id: str) -> None:
        """Stop any running loop before a parent huddle session is deleted."""
        await self._cancel_local_loop(huddle_id)
        self._clear_live_text(huddle_id)
        self._awaiting_input.pop(huddle_id, None)
        self._config_locks.pop(huddle_id, None)

    async def shutdown(self) -> None:
        """Pause the huddles this process drives so they can be resumed elsewhere."""
        for huddle_id in list(self._tasks):
            with contextlib.suppress(Exception):
                await self.pause(huddle_id)

    # ── Loop ──────────────────────────────────────────────────────────

    def _start_loop_task(self, huddle_id: str, *, acting_user_id: str | None = None) -> None:
        previous = self._tasks.get(huddle_id)
        if previous is not None and not previous.done():
            previous.cancel()
        task = asyncio.create_task(
            self._drive(huddle_id, acting_user_id=acting_user_id),
            name=f"huddle-loop-{huddle_id}",
        )
        self._tasks[huddle_id] = task
        task.add_done_callback(lambda done, hid=huddle_id: self._cleanup_task(hid, done))

    def _cleanup_task(self, huddle_id: str, done: asyncio.Task[None]) -> None:
        if self._tasks.get(huddle_id) is done:
            self._tasks.pop(huddle_id, None)

    async def _drive(self, huddle_id: str, *, acting_user_id: str | None) -> None:
        """Run the loop with a watchdog; record a crash as a failed huddle."""
        loop_task = asyncio.current_task()
        assert loop_task is not None
        watchdog = asyncio.create_task(
            self._watch(huddle_id, loop_task, acting_user_id=acting_user_id),
            name=f"huddle-watchdog-{huddle_id}",
        )
        try:
            await self._run_loop(huddle_id, acting_user_id=acting_user_id)
        except (_LoopStoppedError, asyncio.CancelledError):
            # Paused, taken over or deleted; whoever stopped it owns the state.
            pass
        except Exception as exc:  # noqa: BLE001 - surface loop failure on huddle state
            _logger.warning("Huddle loop %s failed: %s", huddle_id, exc, exc_info=True)
            failure = str(exc) or type(exc).__name__

            def fail(state: HuddleState) -> None:
                state.status = "failed"
                state.last_error = failure
                _release_loop(state)

            with contextlib.suppress(Exception):
                await self._update(huddle_id, fail, fenced=True)
        finally:
            watchdog.cancel()
            self._clear_live_text(huddle_id)
            self._awaiting_input.pop(huddle_id, None)

    async def _watch(
        self,
        huddle_id: str,
        loop_task: asyncio.Task[None],
        *,
        acting_user_id: str | None,
    ) -> None:
        """
        Keep the loop's claim alive and stop the loop when it should not run.

        Checks the feature flag in memory every couple of seconds and renews
        the claim with one small write per heartbeat; both only while a loop
        is running.
        """
        since_heartbeat = 0.0
        while not loop_task.done():
            await asyncio.sleep(_FLAG_CHECK_S)
            since_heartbeat += _FLAG_CHECK_S
            if not self._is_enabled():
                # Turned off live: stop now rather than after the current turn.
                await self._halt_loop(
                    huddle_id, loop_task, mark_paused=True, acting_user_id=acting_user_id
                )
                return
            if since_heartbeat < LOOP_HEARTBEAT_S:
                continue
            since_heartbeat = 0.0

            def renew(state: HuddleState) -> None:
                state.loop_heartbeat_at = now_epoch()

            try:
                await self._update(huddle_id, renew, fenced=True)
            except _LoopStoppedError:
                # Paused or taken over from another process, which cannot
                # reach the turns this process is running.
                await self._halt_loop(
                    huddle_id, loop_task, mark_paused=False, acting_user_id=acting_user_id
                )
                return
            except Exception:  # noqa: BLE001 - a missed heartbeat must not kill the watchdog
                _logger.debug("Huddle %s heartbeat failed", huddle_id, exc_info=True)

    async def _halt_loop(
        self,
        huddle_id: str,
        loop_task: asyncio.Task[None],
        *,
        mark_paused: bool,
        acting_user_id: str | None,
    ) -> None:
        """Stop this process's loop and the turns it has in flight."""
        with contextlib.suppress(Exception):
            _, state = await self._load(huddle_id)
            active_ids = state.speaking_participant_ids()
            if mark_paused:
                with contextlib.suppress(_LoopStoppedError):
                    await self._update(huddle_id, self._mark_paused, fenced=True)
            if not active_ids:
                active_ids = [participant.id for participant in state.active_participants()]
            await self._interrupt_participants(state, active_ids, acting_user_id=acting_user_id)
        # Last: cancelling the loop also ends this watchdog.
        loop_task.cancel()

    async def _run_loop(self, huddle_id: str, *, acting_user_id: str | None) -> None:
        while True:
            if not self._is_enabled():
                # Turned off between turns: stop before dispatching another.
                await self._update(huddle_id, self._mark_paused, fenced=True)
                return
            state = await self._update(huddle_id, self._plan_next_turn, fenced=True)
            speaker_ids = state.speaking_participant_ids()
            if not speaker_ids:
                return
            conv = await asyncio.to_thread(self._conversations.get_conversation, huddle_id)
            if conv is None:
                raise _LoopStoppedError
            round_number = state.current_round

            async def take_turn(
                participant: HuddleParticipant,
                conv: Conversation = conv,
                state: HuddleState = state,
                round_number: int = round_number,
            ) -> _TurnResult:
                result = await self._run_participant_turn(
                    conv,
                    state,
                    participant,
                    round_number=round_number,
                    acting_user_id=acting_user_id,
                )
                # Recorded as it lands, so a competitor's finished turn is kept
                # when the round is paused before the others finish.
                await self._record_turn(huddle_id, round_number, result)
                return result

            turns = [
                asyncio.ensure_future(take_turn(participant))
                for participant_id in speaker_ids
                if (participant := state.participant_by_id(participant_id)) is not None
            ]
            try:
                results = await asyncio.gather(*turns)
            finally:
                # One turn failing to record must not leave the others running.
                for turn in turns:
                    turn.cancel()
            await self._settle_turns(huddle_id, list(results))

    @staticmethod
    def _plan_next_turn(state: HuddleState) -> None:
        """Choose who speaks next, starting a new round or ending the run as needed."""
        state.loop_heartbeat_at = now_epoch()
        active = state.active_participants()
        active_ids = {participant.id for participant in active}
        state.pending_participant_ids = [
            pid for pid in state.pending_participant_ids if pid in active_ids
        ]

        debaters = [p for p in active if p.role == "debater"]
        judges = [p for p in active if p.role == "judge"]
        if not active:
            state.status = "paused"
            state.last_error = "No agent is taking part; resume or add an agent to continue"
            _release_loop(state)
            return
        if state.mode == "debate" and (len(debaters) < 2 or len(judges) != 1):
            state.status = "failed"
            state.last_error = "Debate requires at least 2 debaters taking part and 1 judge"
            _release_loop(state)
            return

        if state.mode == "debate" and state.verdict_requested:
            state.current_round = max(1, state.current_round)
            state.pending_participant_ids = [judges[0].id]
        elif not state.pending_participant_ids:
            if state.rounds_used_in_run() >= state.max_rounds:
                state.status = "max_rounds_reached"
                _release_loop(state)
                return
            state.current_round += 1
            if state.mode == "debate":
                state.pending_participant_ids = [*(p.id for p in debaters), judges[0].id]
            else:
                state.pending_participant_ids = [p.id for p in active]

    async def _run_participant_turn(
        self,
        conv: Conversation,
        state: HuddleState,
        participant: HuddleParticipant,
        *,
        round_number: int,
        acting_user_id: str | None,
    ) -> _TurnResult:
        """Run one participant's turn and classify what it produced."""
        if not participant.child_session_id:
            return _TurnResult(participant.id, "error", "This agent has no session")

        force_verdict = (
            state.mode == "debate"
            and participant.role == "judge"
            and (state.verdict_requested or state.rounds_used_in_run() >= state.max_rounds)
        )
        parent_items = await self._list_all_items(conv.id)
        relay_items, relay_cursor = select_relay_items(
            state, participant, parent_items, round_number=round_number
        )
        prompt = format_huddle_turn_input(
            state,
            participant,
            relay_items,
            huddle_id=conv.id,
            round_number=round_number,
            force_verdict=force_verdict,
        )
        instructions = compose_huddle_framework_instructions(
            state,
            participant,
            huddle_id=conv.id,
            workspace_root=conv.workspace,
            force_verdict=force_verdict,
        )
        digest = instructions_digest(instructions)
        if digest != participant.instructions_digest:
            # Terminal harnesses fix their system prompt at launch, so the turn
            # is the one channel every harness reads; sent again only on change.
            prompt = f"[Huddle instructions]\n{instructions}\n\n{prompt}"

        # A reply already on the timeline for this round was written by a run
        # that stopped before noting it: take it instead of asking again. A
        # called verdict is the Judge's second turn of a round, so it is asked.
        for item in reversed(parent_items) if not state.verdict_requested else ():
            meta = item.data.huddle_meta if isinstance(item.data, MessageData) else None
            if (
                meta is not None
                and meta.participant_id == participant.id
                and meta.round == round_number
                and meta.kind != "error"
            ):
                return _TurnResult(
                    participant.id,
                    meta.kind,
                    "",
                    relay_cursor=relay_cursor,
                    instructions_digest=participant.instructions_digest,
                    recorded=True,
                )

        try:
            outcome = await self._executor.execute_turn(
                participant.child_session_id,
                prompt,
                on_delta=lambda delta: self._publish_delta(
                    conv.id, participant.id, round_number, delta
                ),
                on_awaiting_input=lambda waiting: self._mark_awaiting_input(
                    conv.id, participant.id, waiting
                ),
                acting_user_id=acting_user_id,
            )
        except asyncio.CancelledError:
            self._clear_live_text(conv.id, participant.id)
            raise
        except HuddleTurnInterruptedError:
            self._clear_live_text(conv.id, participant.id)
            return _TurnResult(participant.id, "interrupted", "")
        except Exception as exc:  # noqa: BLE001 - surface participant failure inline
            self._clear_live_text(conv.id, participant.id)
            return _TurnResult(participant.id, "error", str(exc) or type(exc).__name__)

        raw_text = outcome.text.strip()
        kind: str = "response"
        text = raw_text or "(empty response)"
        if state.mode == "debate" and participant.role == "judge":
            is_verdict, cleaned = parse_verdict_response(raw_text, force_verdict=force_verdict)
            kind = "verdict" if is_verdict else "judge_note"
            text = cleaned or text
        elif state.mode in {"forum", "competition"} and is_pass_response(raw_text):
            kind, text = "pass", HUDDLE_PASS_TOKEN
        return _TurnResult(
            participant.id,
            kind,
            text,
            child_item_id=outcome.child_item_id,
            relay_cursor=relay_cursor,
            instructions_digest=digest,
        )

    def _mark_awaiting_input(self, huddle_id: str, participant_id: str, waiting: bool) -> None:
        """Note, in memory only, that a participant is blocked on the user, and announce it."""
        waiting_ids = self._awaiting_input.setdefault(huddle_id, set())
        if waiting:
            waiting_ids.add(participant_id)
        else:
            waiting_ids.discard(participant_id)

        async def announce() -> None:
            with contextlib.suppress(Exception):
                _, state = await self._load(huddle_id)
                self._publish_state(huddle_id, state)

        self._spawn(announce())

    async def _record_turn(self, huddle_id: str, round_number: int, result: _TurnResult) -> None:
        """Put one finished turn on the timeline and note the speaker's progress."""
        if result.kind == "interrupted":
            return
        # A huddle paused during the turn keeps nothing of it: the participant
        # is asked again on resume.
        _, current = await self._load(huddle_id)
        if current.status != "running" or current.loop_owner != self._owner_id:
            raise _LoopStoppedError
        participant = current.participant_by_id(result.participant_id)
        if participant is None:
            return
        if not result.recorded:
            await self._append_participant_item(
                huddle_id,
                participant,
                round_number=round_number,
                kind=result.kind,
                text=result.text,
                child_item_id=result.child_item_id,
            )
        # The turn is on the timeline now; its streamed text is done with.
        self._clear_live_text(huddle_id, result.participant_id)
        if result.kind == "error":
            return

        def advance(state: HuddleState) -> bool:
            speaker = state.participant_by_id(result.participant_id)
            if speaker is None:
                return False
            # The turn is on the timeline, so it is noted even when the huddle
            # was paused in the meantime.
            if result.relay_cursor is not None:
                speaker.last_relayed_item_position = result.relay_cursor
            speaker.instructions_digest = result.instructions_digest
            speaker.passed = result.kind == "pass"
            state.pending_participant_ids = [
                pid for pid in state.pending_participant_ids if pid != speaker.id
            ]
            return True

        await self._update(huddle_id, advance)

    async def _settle_turns(self, huddle_id: str, results: list[_TurnResult]) -> None:
        """Decide, once the turns of a step are recorded, whether the huddle goes on."""

        def settle(state: HuddleState) -> None:
            state.loop_heartbeat_at = now_epoch()
            errors = [
                f"{participant.display_name}: {result.text}"
                for result in results
                if result.kind == "error"
                and (participant := state.participant_by_id(result.participant_id)) is not None
            ]
            active = state.active_participants()
            active_ids = {participant.id for participant in active}
            all_passed = bool(active) and all(participant.passed for participant in active)
            if errors:
                state.status = "failed"
                state.last_error = "; ".join(errors)
            elif any(
                # An agent paused mid-turn was stopped on purpose; the round goes on.
                result.kind == "interrupted" and result.participant_id in active_ids
                for result in results
            ):
                state.status = "paused"
                state.last_error = "A participant's turn was interrupted"
            elif any(result.kind == "verdict" for result in results):
                state.status = "verdict_reached"
                state.verdict_requested = False
                state.pending_participant_ids = []
            elif all_passed and (state.mode == "forum" or not state.pending_participant_ids):
                # Forum: everyone's latest turn was a pass. Competition: the
                # same, once the round is complete.
                state.status = "converged"
                state.pending_participant_ids = []
            if state.status != "running":
                _release_loop(state)

        await self._update(huddle_id, settle, fenced=True)

    # ── Timeline writes ───────────────────────────────────────────────

    async def _append_user_message(
        self, huddle_id: str, text: str, user_id: str | None
    ) -> ConversationItem:
        items = await asyncio.to_thread(
            self._conversations.append,
            huddle_id,
            [
                NewConversationItem(
                    type="message",
                    response_id=f"huddle_user_{uuid.uuid4().hex[:12]}",
                    created_by=user_id,
                    data=MessageData(
                        role="user",
                        content=[{"type": "input_text", "text": text}],
                        user_authored=True,
                    ),
                )
            ],
        )
        return items[0]

    async def _append_participant_item(
        self,
        huddle_id: str,
        participant: HuddleParticipant,
        *,
        round_number: int,
        kind: Any,
        text: str,
        child_item_id: str | None = None,
    ) -> ConversationItem:
        meta = HuddleMessageMeta(
            participant_id=participant.id,
            display_name=participant.display_name,
            harness=participant.harness,
            model=participant.model,
            role=participant.role,
            stance=participant.stance,
            round=round_number,
            kind=kind,
            child_session_id=participant.child_session_id or "",
            child_item_id=child_item_id,
        )
        items = await asyncio.to_thread(
            self._conversations.append,
            huddle_id,
            [
                NewConversationItem(
                    type="message",
                    response_id=f"huddle_turn_{uuid.uuid4().hex[:12]}",
                    data=MessageData(
                        role="assistant",
                        content=[{"type": "output_text", "text": text}],
                        agent=participant.display_name,
                        huddle_meta=meta,
                    ),
                )
            ],
        )
        return items[0]

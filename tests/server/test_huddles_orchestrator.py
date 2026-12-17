"""Unit tests for Phase 3 HuddleCoordinator state machines, pause/cancel, and dissolution."""

from __future__ import annotations

import asyncio
from collections.abc import Callable
from pathlib import Path
from typing import Any
from uuid import uuid4

import pytest

from omnigent.db.utils import now_epoch
from omnigent.entities import HuddleState, MessageData
from omnigent.entities.huddle import HUDDLE_LOOP_LEASE_TTL_S
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.server.feature_flags import FEATURES_ENV_VAR, resolve_feature_flags
from omnigent.server.huddles import orchestrator as orchestrator_module
from omnigent.server.huddles.executor import HuddleTurnInterruptedError
from omnigent.server.huddles.orchestrator import (
    HuddleCoordinator,
    HuddleParticipantSpec,
    TurnOutcome,
)
from omnigent.stores.conversation_store import HUDDLE_LABEL_KEY, HUDDLE_LABEL_KEYS
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore
from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore


class FakeTurnExecutor:
    """Deterministic controllable executor for orchestrator unit tests."""

    def __init__(
        self,
        handler: Callable[[str, str, Callable[[str], None]], Any] | None = None,
    ) -> None:
        self._handler = handler
        self.calls: list[tuple[str, str]] = []
        self.cancelled: list[str] = []
        self.created_dirs: list[tuple[str | None, str]] = []
        self.in_flight: int = 0
        self.max_concurrency: int = 0
        self.fail_directories = False
        self.awaiting_input: dict[str, Callable[[bool], None]] = {}

    async def prepare_directory(self, host_id: str | None, directory_path: str) -> str:
        if self.fail_directories:
            raise OmnigentError("host refused the directory", code=ErrorCode.INTERNAL_ERROR)
        self.created_dirs.append((host_id, directory_path))
        Path(directory_path).mkdir(parents=True, exist_ok=True)
        return directory_path

    async def execute_turn(
        self,
        child_session_id: str,
        prompt: str,
        *,
        on_delta: Callable[[str], None],
        on_awaiting_input: Callable[[bool], None] | None = None,
        acting_user_id: str | None = None,
    ) -> TurnOutcome:
        self.calls.append((child_session_id, prompt))
        if on_awaiting_input is not None:
            self.awaiting_input[child_session_id] = on_awaiting_input
        self.in_flight += 1
        self.max_concurrency = max(self.max_concurrency, self.in_flight)
        try:
            if self._handler is None:
                on_delta("ok")
                return TurnOutcome(text="ok", child_item_id=f"ci_{len(self.calls)}")
            result = self._handler(child_session_id, prompt, on_delta)
            if asyncio.iscoroutine(result):
                result = await result
            if isinstance(result, TurnOutcome):
                return result
            text = str(result)
            on_delta(text)
            return TurnOutcome(text=text, child_item_id=f"ci_{len(self.calls)}")
        finally:
            self.in_flight -= 1

    async def cancel_turn(
        self,
        child_session_id: str,
        *,
        acting_user_id: str | None = None,
    ) -> None:
        self.cancelled.append(child_session_id)


async def _wait_for_status(
    coordinator: HuddleCoordinator,
    store: SqlAlchemyConversationStore,
    huddle_id: str,
    target_statuses: set[str],
    *,
    timeout_s: float = 3.0,
) -> HuddleState:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        conv = store.get_conversation(huddle_id)
        if conv is not None and conv.huddle_state is not None:
            state = HuddleState.model_validate(conv.huddle_state)
            if state.status in target_statuses and not coordinator.is_running_in_memory(huddle_id):
                return state
        await asyncio.sleep(0.01)
    raise AssertionError(f"Timed out waiting for huddle {huddle_id} to reach {target_statuses}")


def _make_stores(tmp_path: Path) -> tuple[SqlAlchemyConversationStore, SqlAlchemyPermissionStore]:
    db_uri = f"sqlite:///{tmp_path / 'huddles_orch.db'}"
    return SqlAlchemyConversationStore(db_uri), SqlAlchemyPermissionStore(db_uri)


def _spec(
    harness: str,
    model: str,
    *,
    display_name: str | None = None,
    role: str = "participant",
    stance: str | None = None,
    participant_id: str | None = None,
) -> HuddleParticipantSpec:
    return HuddleParticipantSpec(
        id=participant_id,
        harness=harness,
        model=model,
        agent_id=uuid4().hex,
        display_name=display_name,
        role=role,  # type: ignore[arg-type]
        stance=stance,
    )


def _keep(participant: Any, *, display_name: str | None = None) -> HuddleParticipantSpec:
    """A config-patch entry that keeps an existing participant as it is."""
    return HuddleParticipantSpec(
        id=participant.id,
        harness=participant.harness,
        model=participant.model,
        agent_id=participant.agent_id or uuid4().hex,
        display_name=display_name or participant.display_name,
        role=participant.role,
        stance=participant.stance,
    )


def _coordinator(
    tmp_path: Path, executor: FakeTurnExecutor
) -> tuple[HuddleCoordinator, SqlAlchemyConversationStore, SqlAlchemyPermissionStore]:
    conv_store, perm_store = _make_stores(tmp_path)
    flags = resolve_feature_flags({FEATURES_ENV_VAR: "huddles"})
    coordinator = HuddleCoordinator(
        conversation_store=conv_store,
        permission_store=perm_store,
        feature_flags_getter=lambda: flags,
        executor=executor,
    )
    return coordinator, conv_store, perm_store


FORUM_PAIR = [("claude-native", "claude-opus-4-7"), ("codex-native", "gpt-5-codex")]


def _kinds(store: SqlAlchemyConversationStore, huddle_id: str) -> list[str]:
    return [
        item.data.huddle_meta.kind
        for item in store.list_items(huddle_id, limit=200, order="asc").data
        if isinstance(item.data, MessageData) and item.data.huddle_meta is not None
    ]


class TestForumOrchestrator:
    @pytest.mark.asyncio
    async def test_forum_round_robin_converges_on_all_pass_and_resumes_on_followup(
        self, tmp_path: Path
    ) -> None:
        replies = iter(
            ["Proposal A: use JWT.", "Proposal B: add short expiry.", "[PASS]", "[PASS]"]
        )
        executor = FakeTurnExecutor(lambda *_: next(replies, "[PASS]"))
        coordinator, conv_store, _ = _coordinator(tmp_path, executor)

        parent, _ = await coordinator.create_huddle(
            mode="forum",
            prompt="Design our auth flow",
            participants=[_spec(*pair) for pair in FORUM_PAIR],
            owner_user_id="alice",
        )
        state = await _wait_for_status(coordinator, conv_store, parent.id, {"converged"})
        assert state.current_round == 2
        c1, c2 = (p.child_session_id for p in state.participants)
        assert [cid for cid, _ in executor.calls] == [c1, c2, c1, c2]
        assert _kinds(conv_store, parent.id) == ["response", "response", "pass", "pass"]
        # The rules travel once per participant, not with every turn.
        assert [("[Huddle instructions]" in prompt) for _, prompt in executor.calls] == [
            True,
            True,
            False,
            False,
        ]

        # A follow-up starts a fresh run with its own round budget.
        await coordinator.post_user_message(
            parent.id, "What about refresh rotation?", acting_user_id="alice"
        )
        state2 = await _wait_for_status(coordinator, conv_store, parent.id, {"converged"})
        assert state2.run_start_round == 2
        assert state2.current_round == 3

    @pytest.mark.asyncio
    async def test_resume_continues_mid_round_and_keeps_the_round_budget(
        self, tmp_path: Path
    ) -> None:
        blocked = asyncio.Event()
        release = asyncio.Event()

        async def handler(child_id: str, prompt: str, on_delta: Callable[[str], None]) -> str:
            if len(executor.calls) == 2:
                blocked.set()
                await release.wait()
            return f"turn {len(executor.calls)}"

        executor = FakeTurnExecutor(handler)
        coordinator, conv_store, _ = _coordinator(tmp_path, executor)
        parent, initial = await coordinator.create_huddle(
            mode="forum",
            prompt="Discuss caching",
            participants=[_spec(*pair) for pair in FORUM_PAIR],
            max_rounds=2,
        )
        c1, c2 = (p.child_session_id for p in initial.participants)
        await asyncio.wait_for(blocked.wait(), timeout=2.0)

        paused = await coordinator.pause(parent.id)
        assert paused.status == "paused"
        assert paused.pending_participant_ids == [initial.participants[1].id]
        assert c2 in executor.cancelled

        release.set()
        await coordinator.resume(parent.id)
        done = await _wait_for_status(coordinator, conv_store, parent.id, {"max_rounds_reached"})
        # The interrupted speaker goes again in the same round; no round is skipped or added.
        assert [cid for cid, _ in executor.calls] == [c1, c2, c2, c1, c2]
        assert done.current_round == 2

        with pytest.raises(OmnigentError) as exhausted:
            await coordinator.resume(parent.id)
        assert exhausted.value.code == ErrorCode.CONFLICT
        await coordinator.update_config(parent.id, max_rounds=3)
        await coordinator.resume(parent.id)
        extended = await _wait_for_status(
            coordinator, conv_store, parent.id, {"max_rounds_reached"}
        )
        assert extended.current_round == 3

    @pytest.mark.asyncio
    async def test_pause_unlocks_edits_and_dissolution(self, tmp_path: Path) -> None:
        started = asyncio.Event()

        async def blocking_handler(*_: Any) -> str:
            started.set()
            await asyncio.Event().wait()
            return "never"

        executor = FakeTurnExecutor(blocking_handler)
        coordinator, conv_store, perm_store = _coordinator(tmp_path, executor)
        parent, initial = await coordinator.create_huddle(
            mode="forum",
            prompt="Discuss caching",
            participants=[
                _spec(*FORUM_PAIR[0], display_name="Alpha"),
                _spec(*FORUM_PAIR[1], display_name="Beta"),
            ],
            owner_user_id="alice",
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)

        with pytest.raises(OmnigentError) as running_edit:
            await coordinator.update_config(parent.id, max_rounds=5)
        assert running_edit.value.code == ErrorCode.CONFLICT

        paused = await coordinator.pause(parent.id, acting_user_id="alice")
        assert paused.status == "paused"
        assert paused.speaking_participant_ids() == []
        assert initial.participants[0].child_session_id in executor.cancelled
        p1, p2 = paused.participants

        # A rejected edit changes nothing: no rename, no extra session.
        with pytest.raises(OmnigentError) as duplicate:
            await coordinator.update_config(
                parent.id,
                participants=[
                    _keep(p1, display_name="Same"),
                    _keep(p2),
                    _spec("pi-native", "gemini-2.5-pro", display_name="same"),
                ],
            )
        assert duplicate.value.code == ErrorCode.INVALID_INPUT
        alpha_child = conv_store.get_conversation(p1.child_session_id or "")
        assert alpha_child is not None and alpha_child.title == "Alpha"
        assert len(conv_store.list_child_conversation_ids_by_parent([parent.id])[parent.id]) == 2

        edited = await coordinator.update_config(
            parent.id,
            max_rounds=6,
            participants=[_keep(p2, display_name="Lead Beta"), _keep(p1)],
        )
        assert edited["huddle"]["max_rounds"] == 6
        beta_child = conv_store.get_conversation(p2.child_session_id or "")
        assert beta_child is not None and beta_child.title == "Lead Beta"

        dissolved = await coordinator.update_config(
            parent.id, participants=[_keep(p2, display_name="Lead Beta")]
        )
        assert dissolved == {"dissolved": True, "session_id": p2.child_session_id}
        assert conv_store.get_conversation(parent.id) is None
        assert conv_store.get_conversation(p1.child_session_id or "") is None
        survivor = conv_store.get_conversation(p2.child_session_id or "")
        assert survivor is not None
        assert survivor.kind == "default"
        assert survivor.parent_conversation_id is None
        assert survivor.root_conversation_id == survivor.id
        assert not (set(survivor.labels) & HUDDLE_LABEL_KEYS)
        assert survivor.huddle_state is None
        grants, _ = perm_store.list_for_session(survivor.id)
        assert any(g.user_id == "alice" for g in grants)

    @pytest.mark.asyncio
    async def test_agent_paused_mid_turn_sits_out_while_the_others_go_on(
        self, tmp_path: Path
    ) -> None:
        second_started = asyncio.Event()
        turns = 0

        async def handler(child_id: str, *_: Any) -> str:
            nonlocal turns
            turns += 1
            if turns == 1:
                return "Opening view."
            if turns == 2:
                second_started.set()
                # A cancelled turn ends the way the real executor reports it.
                while child_id not in executor.cancelled:
                    await asyncio.sleep(0.01)
                raise HuddleTurnInterruptedError()
            return "[PASS]"

        executor = FakeTurnExecutor(handler)
        coordinator, conv_store, _ = _coordinator(tmp_path, executor)
        parent, initial = await coordinator.create_huddle(
            mode="forum",
            prompt="Hello",
            participants=[
                *(_spec(*pair) for pair in FORUM_PAIR),
                _spec("claude-native", "claude-sonnet-4-5"),
            ],
        )
        a, b, c = initial.participants
        await asyncio.wait_for(second_started.wait(), timeout=2.0)

        # Its turn is cancelled and the huddle keeps running without it.
        paused = await coordinator.set_participant_paused(parent.id, b.id, True)
        assert paused.status == "running"
        assert b.child_session_id in executor.cancelled
        state = await _wait_for_status(coordinator, conv_store, parent.id, {"converged"})
        assert [p.paused for p in state.participants] == [False, True, False]
        assert [child_id for child_id, _ in executor.calls] == [
            a.child_session_id,
            b.child_session_id,
            c.child_session_id,
            a.child_session_id,
        ]
        assert _kinds(conv_store, parent.id) == ["response", "pass", "pass"]

        # One agent must keep taking part.
        await coordinator.set_participant_paused(parent.id, a.id, True)
        with pytest.raises(OmnigentError) as last_one:
            await coordinator.set_participant_paused(parent.id, c.id, True)
        assert last_one.value.code == ErrorCode.CONFLICT
        await coordinator.set_participant_paused(parent.id, a.id, False)

        # Resumed, it speaks again from the next round on.
        await coordinator.set_participant_paused(parent.id, b.id, False)
        await coordinator.post_user_message(parent.id, "Once more")
        await _wait_for_status(coordinator, conv_store, parent.id, {"converged"})
        assert [child_id for child_id, _ in executor.calls[4:]] == [
            a.child_session_id,
            b.child_session_id,
            c.child_session_id,
        ]

    @pytest.mark.asyncio
    async def test_failed_turn_keeps_the_speaker_pending_and_model_swap_rebriefs(
        self, tmp_path: Path
    ) -> None:
        def handler(child_id: str, prompt: str, on_delta: Callable[[str], None]) -> str:
            if len(executor.calls) == 2:
                raise OmnigentError("rate limited", code=ErrorCode.INTERNAL_ERROR)
            return "[PASS]" if len(executor.calls) > 3 else f"turn {len(executor.calls)}"

        executor = FakeTurnExecutor(handler)
        coordinator, conv_store, _ = _coordinator(tmp_path, executor)
        parent, _ = await coordinator.create_huddle(
            mode="forum",
            prompt="Review the API",
            participants=[_spec(*pair) for pair in FORUM_PAIR],
        )
        failed = await _wait_for_status(coordinator, conv_store, parent.id, {"failed"})
        p1, p2 = failed.participants
        assert failed.pending_participant_ids == [p2.id]
        assert "rate limited" in (failed.last_error or "")
        assert _kinds(conv_store, parent.id) == ["response", "error"]

        # Swap the failing agent's model: it gets a fresh session, briefed from the start.
        swapped_spec = HuddleParticipantSpec(
            id=p2.id, harness=p2.harness, model="gpt-5.4", agent_id=uuid4().hex
        )
        swapped = await coordinator.update_config(
            parent.id, participants=[_keep(p1), swapped_spec]
        )
        new_p2 = swapped["huddle"]["participants"][1]
        assert new_p2["model"] == "gpt-5.4"
        assert new_p2["child_session_id"] != p2.child_session_id
        retired = conv_store.get_conversation(p2.child_session_id or "")
        assert retired is not None and "replaced" in (retired.title or "")

        await coordinator.resume(parent.id)
        await _wait_for_status(coordinator, conv_store, parent.id, {"converged"})
        retry_child, retry_prompt = executor.calls[2]
        assert retry_child == new_p2["child_session_id"]
        assert "[Huddle instructions]" in retry_prompt
        assert "Review the API" in retry_prompt
        assert "turn 1" in retry_prompt

    @pytest.mark.asyncio
    async def test_a_live_loop_elsewhere_is_left_alone_and_a_dead_one_reads_paused(
        self, tmp_path: Path
    ) -> None:
        executor = FakeTurnExecutor(lambda *_: "[PASS]")
        coordinator, conv_store, _ = _coordinator(tmp_path, executor)
        parent, _ = await coordinator.create_huddle(
            mode="forum", prompt="Hello", participants=[_spec(*pair) for pair in FORUM_PAIR]
        )
        state = await _wait_for_status(coordinator, conv_store, parent.id, {"converged"})

        def stored_as_running(heartbeat_at: int) -> None:
            conv_store.set_huddle_state(
                parent.id,
                {
                    **state.model_dump(mode="json"),
                    "status": "running",
                    "loop_owner": "another-process",
                    "loop_heartbeat_at": heartbeat_at,
                },
            )

        stored_as_running(now_epoch())
        live = conv_store.get_conversation(parent.id)
        assert live is not None
        assert (await coordinator.snapshot_view(live) or {})["status"] == "running"
        # Neither a second loop nor an edit may run against it.
        assert (await coordinator.resume(parent.id)).status == "running"
        assert not coordinator.is_running_in_memory(parent.id)
        with pytest.raises(OmnigentError) as busy:
            await coordinator.post_user_message(parent.id, "Second driver?")
        assert busy.value.code == ErrorCode.CONFLICT
        assert len(executor.calls) == 2

        # A pause from this process reaches it through the stored state.
        assert (await coordinator.pause(parent.id)).status == "paused"

        stored_as_running(now_epoch() - HUDDLE_LOOP_LEASE_TTL_S - 1)
        dead = conv_store.get_conversation(parent.id)
        assert dead is not None
        # Shown as paused without a write; the next action is what stores it.
        assert (await coordinator.snapshot_view(dead) or {})["status"] == "paused"
        unchanged = conv_store.get_conversation(parent.id)
        assert unchanged is not None and unchanged.huddle_state == dead.huddle_state
        assert HUDDLE_LABEL_KEYS & set(unchanged.labels) == {
            HUDDLE_LABEL_KEY,
            "omnigent.huddle.mode",
        }
        assert (await coordinator.resume(parent.id)).loop_owner != "another-process"
        await _wait_for_status(coordinator, conv_store, parent.id, {"converged"})


class TestCompetitionOrchestrator:
    @pytest.mark.asyncio
    async def test_competition_runs_parallel_creates_subdirs_relays_peers_and_picks_winner(
        self, tmp_path: Path
    ) -> None:
        workspace = tmp_path / "repo"
        workspace.mkdir()
        round1_barrier = asyncio.Barrier(2)

        async def parallel_handler(
            child_id: str, prompt: str, on_delta: Callable[[str], None]
        ) -> str:
            if "Round 1: your turn" in prompt:
                await asyncio.wait_for(round1_barrier.wait(), timeout=2.0)
                return f"Round 1 solution from {child_id}"
            return "[PASS]"

        executor = FakeTurnExecutor(parallel_handler)
        coordinator, conv_store, _ = _coordinator(tmp_path, executor)
        parent, initial = await coordinator.create_huddle(
            mode="competition",
            prompt="Implement a fast LRU cache",
            participants=[
                _spec(*FORUM_PAIR[0], display_name="Fast A"),
                _spec(*FORUM_PAIR[1], display_name="Fast B"),
            ],
            workspace=str(workspace),
            owner_user_id="alice",
        )
        assert len(executor.created_dirs) == 2
        for _, dir_path in executor.created_dirs:
            assert "/.huddles/" in dir_path
            assert Path(dir_path).is_dir()

        state = await _wait_for_status(coordinator, conv_store, parent.id, {"converged"})
        assert executor.max_concurrency == 2
        c1, c2 = (p.child_session_id or "" for p in initial.participants)
        round2 = dict(call for call in executor.calls if "Round 2: your turn" in call[1])
        assert f"Round 1 solution from {c2}" in round2[c1]
        assert f"Round 1 solution from {c1}" in round2[c2]
        # Round 1 was blind: neither saw the other's answer.
        round1 = dict(call for call in executor.calls if "Round 1: your turn" in call[1])
        assert "Round 1 solution" not in round1[c1] + round1[c2]

        p1, p2 = state.participants
        added = await coordinator.update_config(
            parent.id,
            participants=[
                _keep(p1),
                _keep(p2),
                _spec("pi-native", "gemini-2.5-pro", display_name="Fast C"),
            ],
        )
        assert len(added["huddle"]["participants"]) == 3
        assert len(executor.created_dirs) == 3

        assert await coordinator.pick_winner(parent.id, p1.id) == {
            "winner_participant_id": p1.id,
            "child_session_id": c1,
        }

    @pytest.mark.asyncio
    async def test_pause_mid_round_keeps_the_turns_already_finished(self, tmp_path: Path) -> None:
        workspace = tmp_path / "repo"
        workspace.mkdir()
        slow_started = asyncio.Event()
        turns = 0

        async def handler(*_: Any) -> str:
            nonlocal turns
            turns += 1
            if turns == 2:
                slow_started.set()
                await asyncio.Event().wait()
            return f"Solution {turns}"

        executor = FakeTurnExecutor(handler)
        coordinator, conv_store, _ = _coordinator(tmp_path, executor)
        parent, _ = await coordinator.create_huddle(
            mode="competition",
            prompt="Implement a fast LRU cache",
            participants=[_spec(*pair) for pair in FORUM_PAIR],
            max_rounds=1,
            workspace=str(workspace),
        )
        await asyncio.wait_for(slow_started.wait(), timeout=2.0)
        fast_child, slow_child = (child_id for child_id, _ in executor.calls)
        for _ in range(200):
            if _kinds(conv_store, parent.id) == ["response"]:
                break
            await asyncio.sleep(0.01)

        # The competitor that finished is on the timeline and owes nothing more.
        paused = await coordinator.pause(parent.id)
        assert _kinds(conv_store, parent.id) == ["response"]
        assert [
            paused.participant_by_id(pid).child_session_id  # type: ignore[union-attr]
            for pid in paused.pending_participant_ids
        ] == [slow_child]

        await coordinator.resume(parent.id)
        await _wait_for_status(coordinator, conv_store, parent.id, {"max_rounds_reached"})
        assert [child_id for child_id, _ in executor.calls] == [fast_child, slow_child, slow_child]
        assert _kinds(conv_store, parent.id) == ["response", "response"]

    @pytest.mark.asyncio
    async def test_failed_create_leaves_no_sessions_behind(self, tmp_path: Path) -> None:
        executor = FakeTurnExecutor()
        executor.fail_directories = True
        coordinator, conv_store, _ = _coordinator(tmp_path, executor)
        with pytest.raises(OmnigentError):
            await coordinator.create_huddle(
                mode="competition",
                prompt="Build it",
                participants=[_spec(*pair) for pair in FORUM_PAIR],
                workspace=str(tmp_path),
            )
        assert conv_store.list_conversations(limit=10, kind=None).data == []

        with pytest.raises(OmnigentError) as no_workspace:
            await coordinator.create_huddle(
                mode="competition",
                prompt="Build it",
                participants=[_spec(*pair) for pair in FORUM_PAIR],
            )
        assert no_workspace.value.code == ErrorCode.INVALID_INPUT


DEBATE_ROSTER = [
    ("claude-native", "claude-opus-4-7", "debater"),
    ("codex-native", "gpt-5-codex", "debater"),
    ("claude-native", "claude-sonnet-4-6", "judge"),
]


class TestDebateOrchestrator:
    @pytest.mark.asyncio
    async def test_debate_cadence_and_judge_verdict(self, tmp_path: Path) -> None:
        judge_turns = 0

        def handler(child_id: str, prompt: str, on_delta: Callable[[str], None]) -> str:
            nonlocal judge_turns
            if "the Judge's turn" in prompt:
                judge_turns += 1
                if judge_turns == 1:
                    return "Round 1 note: address operational complexity next."
                return "[VERDICT]\nMonolith wins for small teams."
            return f"Argument from {child_id}"

        executor = FakeTurnExecutor(handler)
        coordinator, conv_store, _ = _coordinator(tmp_path, executor)
        parent, initial = await coordinator.create_huddle(
            mode="debate",
            prompt="Monolith vs microservices",
            participants=[_spec(h, m, role=role) for h, m, role in DEBATE_ROSTER],
            owner_user_id="alice",
        )
        state = await _wait_for_status(coordinator, conv_store, parent.id, {"verdict_reached"})
        assert state.current_round == 2
        d1, d2, judge = (p.child_session_id for p in initial.participants)
        assert [cid for cid, _ in executor.calls] == [d1, d2, judge, d1, d2, judge]
        assert _kinds(conv_store, parent.id)[-1] == "verdict"
        # With two debaters, neither they nor the Judge can sit out.
        with pytest.raises(OmnigentError) as too_few:
            await coordinator.set_participant_paused(parent.id, state.participants[0].id, True)
        assert too_few.value.code == ErrorCode.CONFLICT
        with pytest.raises(OmnigentError) as no_judge:
            await coordinator.set_participant_paused(parent.id, state.participants[2].id, True)
        assert no_judge.value.code == ErrorCode.INVALID_INPUT

    @pytest.mark.asyncio
    async def test_debate_takes_more_than_two_debaters(self, tmp_path: Path) -> None:
        turns = 0

        def handler(*_: Any) -> str:
            nonlocal turns
            turns += 1
            return "[VERDICT] Decided." if turns in (4, 8) else f"Argument {turns}."

        executor = FakeTurnExecutor(handler)
        coordinator, conv_store, _ = _coordinator(tmp_path, executor)
        roster = [*DEBATE_ROSTER[:2], ("claude-native", "claude-sonnet-4-5", "debater")]
        parent, _ = await coordinator.create_huddle(
            mode="debate",
            prompt="Monolith vs microservices",
            participants=[
                *(_spec(h, m, role=role) for h, m, role in roster),
                _spec(*DEBATE_ROSTER[2][:2], role="judge"),
            ],
        )
        state = await _wait_for_status(coordinator, conv_store, parent.id, {"verdict_reached"})
        d1, d2, d3, judge = state.participants
        # Every debater speaks, in order, before the Judge.
        assert [child_id for child_id, _ in executor.calls] == [
            p.child_session_id for p in (d1, d2, d3, judge)
        ]

        # A fourth agent added once the debate stopped joins as a debater.
        added = await coordinator.update_config(
            parent.id,
            participants=[
                _keep(d1),
                _keep(d2),
                _keep(d3),
                HuddleParticipantSpec(
                    harness="codex-native", model="gpt-5.4", agent_id=uuid4().hex, stance="Neither"
                ),
                _keep(judge),
            ],
        )
        d4 = added["huddle"]["participants"][-1]
        assert (d4["role"], d4["stance"]) == ("debater", "Neither")

        # With three debaters left taking part, one can sit out; the round skips it.
        await coordinator.set_participant_paused(parent.id, d2.id, True)
        await coordinator.post_user_message(parent.id, "Second topic")
        await _wait_for_status(coordinator, conv_store, parent.id, {"verdict_reached"})
        assert [child_id for child_id, _ in executor.calls[4:]] == [
            d1.child_session_id,
            d3.child_session_id,
            d4["child_session_id"],
            judge.child_session_id,
        ]

        # The Judge stays, and so do at least two debaters.
        for kept in ([d1, d2, d3], [d1, judge]):
            with pytest.raises(OmnigentError) as invalid:
                await coordinator.update_config(parent.id, participants=[_keep(p) for p in kept])
            assert invalid.value.code == ErrorCode.INVALID_INPUT

    @pytest.mark.asyncio
    async def test_final_round_and_call_verdict_force_the_judge_ruling(
        self, tmp_path: Path
    ) -> None:
        started = asyncio.Event()

        async def handler(child_id: str, prompt: str, on_delta: Callable[[str], None]) -> str:
            if "Final Verdict is requested" in prompt:
                return "Side A is more persuasive."
            started.set()
            await asyncio.Event().wait()
            return "never"

        executor = FakeTurnExecutor(handler)
        coordinator, conv_store, _ = _coordinator(tmp_path, executor)
        parent, initial = await coordinator.create_huddle(
            mode="debate",
            prompt="Tabs vs spaces",
            participants=[_spec(h, m, role=role) for h, m, role in DEBATE_ROSTER],
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)

        # Returns at once; the Judge's turn runs in the background and can be paused.
        requested = await coordinator.call_verdict(parent.id)
        assert requested.status == "running"
        assert initial.participants[0].child_session_id in executor.cancelled
        done = await _wait_for_status(coordinator, conv_store, parent.id, {"verdict_reached"})
        assert done.verdict_requested is False
        assert _kinds(conv_store, parent.id) == ["verdict"]
        assert "Conclude the debate now" in executor.calls[-1][1]

        with pytest.raises(OmnigentError) as again:
            await coordinator.call_verdict(parent.id)
        assert again.value.code == ErrorCode.CONFLICT

    @pytest.mark.asyncio
    async def test_last_round_asks_the_judge_for_the_verdict(self, tmp_path: Path) -> None:
        executor = FakeTurnExecutor(lambda *_: "A point, no marker.")
        coordinator, conv_store, _ = _coordinator(tmp_path, executor)
        parent, _ = await coordinator.create_huddle(
            mode="debate",
            prompt="Tabs vs spaces",
            participants=[_spec(h, m, role=role) for h, m, role in DEBATE_ROSTER],
            max_rounds=1,
        )
        await _wait_for_status(coordinator, conv_store, parent.id, {"verdict_reached"})
        assert _kinds(conv_store, parent.id) == ["response", "response", "verdict"]


class TestLiveFlagToggleAndRecovery:
    @pytest.mark.asyncio
    async def test_flag_off_stops_between_turns_and_deleted_child_is_dropped(
        self, tmp_path: Path
    ) -> None:
        conv_store, perm_store = _make_stores(tmp_path)
        enabled = True

        def handler(*_: Any) -> str:
            nonlocal enabled
            enabled = False
            return "First turn output."

        executor = FakeTurnExecutor(handler)
        coordinator = HuddleCoordinator(
            conversation_store=conv_store,
            permission_store=perm_store,
            feature_flags_getter=lambda: resolve_feature_flags(
                {FEATURES_ENV_VAR: "huddles" if enabled else "-huddles"}
            ),
            executor=executor,
        )
        parent, initial = await coordinator.create_huddle(
            mode="forum",
            prompt="Check live flag shutoff",
            participants=[_spec(*pair) for pair in FORUM_PAIR],
        )
        paused = await _wait_for_status(coordinator, conv_store, parent.id, {"paused"})
        assert paused.speaking_participant_ids() == []
        assert len(executor.calls) == 1

        deleted_child_id = initial.participants[1].child_session_id or ""
        assert await conv_store.delete_conversation(deleted_child_id) is True
        enabled = True
        reloaded = conv_store.get_conversation(parent.id)
        assert reloaded is not None
        kept = initial.participants[0]
        view = await coordinator.snapshot_view(reloaded) or {}
        assert [p["id"] for p in view["participants"]] == [kept.id]
        # Reading stores nothing; a stale roster naming the deleted agent is refused.
        unchanged = conv_store.get_conversation(parent.id)
        assert unchanged is not None and unchanged.huddle_state == reloaded.huddle_state
        with pytest.raises(OmnigentError) as gone:
            await coordinator.update_config(
                parent.id, participants=[_keep(p) for p in initial.participants]
            )
        assert gone.value.code == ErrorCode.INVALID_INPUT
        # The next action on the huddle is what forgets the agent for good.
        resumed = await coordinator.resume(parent.id)
        assert [p.id for p in resumed.participants] == [kept.id]
        await _wait_for_status(coordinator, conv_store, parent.id, {"paused"})

    @pytest.mark.asyncio
    async def test_flag_off_mid_turn_cancels_the_turn_and_awaiting_input_is_shown(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(orchestrator_module, "_FLAG_CHECK_S", 0.02)
        conv_store, perm_store = _make_stores(tmp_path)
        enabled = True
        started = asyncio.Event()

        async def blocking_handler(
            _child_id: str, _prompt: str, on_delta: Callable[[str], None]
        ) -> str:
            on_delta("Thinking it ")
            on_delta("through")
            started.set()
            await asyncio.Event().wait()
            return "never"

        executor = FakeTurnExecutor(blocking_handler)
        coordinator = HuddleCoordinator(
            conversation_store=conv_store,
            permission_store=perm_store,
            feature_flags_getter=lambda: resolve_feature_flags(
                {FEATURES_ENV_VAR: "huddles" if enabled else "-huddles"}
            ),
            executor=executor,
        )
        parent, initial = await coordinator.create_huddle(
            mode="forum",
            prompt="Long turn",
            participants=[_spec(*pair) for pair in FORUM_PAIR],
        )
        await asyncio.wait_for(started.wait(), timeout=2.0)
        first = initial.participants[0]

        # A page opened mid-turn reads what the speaker has streamed so far.
        mid_turn = conv_store.get_conversation(parent.id)
        assert mid_turn is not None
        assert (await coordinator.snapshot_view(mid_turn) or {})["live_text"] == {
            first.id: {"round": 1, "text": "Thinking it through"}
        }

        # A participant blocked on an approval is named on the view, not in the stored state.
        executor.awaiting_input[first.child_session_id or ""](True)
        assert (await coordinator.snapshot_view(mid_turn) or {})[
            "awaiting_input_participant_ids"
        ] == [first.id]

        enabled = False
        paused = await _wait_for_status(coordinator, conv_store, parent.id, {"paused"})
        assert paused.speaking_participant_ids() == []
        assert first.child_session_id in executor.cancelled
        assert len(executor.calls) == 1
        stopped = conv_store.get_conversation(parent.id)
        assert stopped is not None
        stopped_view = await coordinator.snapshot_view(stopped) or {}
        assert stopped_view["live_text"] == {}
        assert stopped_view["awaiting_input_participant_ids"] == []

    @pytest.mark.asyncio
    async def test_reply_already_on_the_timeline_is_not_asked_again(self, tmp_path: Path) -> None:
        second_started = asyncio.Event()
        turns = 0

        async def handler(*_: Any) -> str:
            nonlocal turns
            turns += 1
            if turns == 1:
                return "First answer."
            if turns == 2:
                second_started.set()
                await asyncio.Event().wait()
            return "[PASS]"

        executor = FakeTurnExecutor(handler)
        coordinator, conv_store, _ = _coordinator(tmp_path, executor)
        parent, _ = await coordinator.create_huddle(
            mode="forum", prompt="Hello", participants=[_spec(*pair) for pair in FORUM_PAIR]
        )
        await asyncio.wait_for(second_started.wait(), timeout=2.0)
        paused = await coordinator.pause(parent.id)
        p1, p2 = paused.participants
        assert paused.pending_participant_ids == [p2.id]

        # As if the server died after writing the first reply, before noting it.
        conv_store.set_huddle_state(
            parent.id,
            {**paused.model_dump(mode="json"), "pending_participant_ids": [p1.id, p2.id]},
        )
        await coordinator.resume(parent.id)
        await _wait_for_status(coordinator, conv_store, parent.id, {"converged"})
        assert [child_id for child_id, _ in executor.calls] == [
            p1.child_session_id,
            p2.child_session_id,
            p2.child_session_id,
            p1.child_session_id,
        ]
        assert _kinds(conv_store, parent.id) == ["response", "pass", "pass"]

    @pytest.mark.asyncio
    async def test_a_create_that_stopped_half_way_is_finished_by_the_next_run(
        self, tmp_path: Path
    ) -> None:
        executor = FakeTurnExecutor(lambda *_: "[PASS]")
        coordinator, conv_store, _ = _coordinator(tmp_path, executor)
        parent, _ = await coordinator.create_huddle(
            mode="forum",
            prompt="Hello",
            participants=[
                *(_spec(*pair) for pair in FORUM_PAIR),
                _spec("claude-native", "claude-sonnet-4-5"),
            ],
        )
        state = await _wait_for_status(coordinator, conv_store, parent.id, {"converged"})
        _, p2, p3 = state.participants

        # As if it died with one session made but not noted, and one not made.
        assert await conv_store.delete_conversation(p3.child_session_id or "") is True
        half_made = state.model_dump(mode="json")
        half_made["participants"][1]["child_session_id"] = None
        half_made["participants"][2]["child_session_id"] = None
        conv_store.set_huddle_state(parent.id, half_made)

        await coordinator.post_user_message(parent.id, "Carry on")
        finished = await _wait_for_status(coordinator, conv_store, parent.id, {"converged"})
        child_ids = [p.child_session_id for p in finished.participants]
        assert child_ids[1] == p2.child_session_id
        assert child_ids[2] not in {None, p3.child_session_id}
        assert set(
            conv_store.list_child_conversation_ids_by_parent([parent.id])[parent.id]
        ) == set(child_ids)
        assert {child_id for child_id, _ in executor.calls[3:]} == set(child_ids)

    @pytest.mark.asyncio
    async def test_interrupted_dissolution_blocks_rounds_and_saving_again_finishes_it(
        self, tmp_path: Path
    ) -> None:
        executor = FakeTurnExecutor(lambda *_: "[PASS]")
        coordinator, conv_store, _ = _coordinator(tmp_path, executor)
        parent, _ = await coordinator.create_huddle(
            mode="forum", prompt="Hello", participants=[_spec(*pair) for pair in FORUM_PAIR]
        )
        state = await _wait_for_status(coordinator, conv_store, parent.id, {"converged"})
        survivor_id = state.participants[0].child_session_id

        # As if the server died right after claiming the dissolution.
        conv_store.set_huddle_state(
            parent.id,
            {
                **state.model_dump(mode="json"),
                "status": "dissolving",
                "survivor_session_id": survivor_id,
            },
        )
        with pytest.raises(OmnigentError) as blocked:
            await coordinator.post_user_message(parent.id, "One more round?")
        assert blocked.value.code == ErrorCode.CONFLICT

        assert await coordinator.update_config(parent.id) == {
            "dissolved": True,
            "session_id": survivor_id,
        }
        assert conv_store.get_conversation(parent.id) is None
        survivor = conv_store.get_conversation(survivor_id or "")
        assert survivor is not None and survivor.parent_conversation_id is None

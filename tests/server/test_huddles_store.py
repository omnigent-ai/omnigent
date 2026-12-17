"""Unit tests for Phase 1 Huddles domain entities, store isolation, and N=1 dissolution."""

from __future__ import annotations

from pathlib import Path
from uuid import uuid4

import pytest

from omnigent.entities import (
    Conversation,
    HuddleMessageMeta,
    HuddleParticipant,
    HuddleState,
    MessageData,
    NewConversationItem,
    assign_indexed_display_names,
    competition_subdir_relative,
    parse_item_data,
    sanitize_huddle_slug,
    validate_huddle_roster,
)
from omnigent.entities import huddle as huddle_entities
from omnigent.entities.huddle import (
    HUDDLE_LOOP_LEASE_TTL_S,
    HUDDLE_STATE_VERSION,
    displayed_huddle_status,
)
from omnigent.server.feature_flags import FEATURES_ENV_VAR, Feature, resolve_feature_flags
from omnigent.server.host_session_recovery import _is_non_huddle_child
from omnigent.stores.conversation_store import (
    HUDDLE_LABEL_KEY,
    HUDDLE_LABEL_KEYS,
    HUDDLE_MODE_LABEL_KEY,
    HUDDLE_PARENT_ID_LABEL_KEY,
    pinned_label_key,
)
from omnigent.stores.conversation_store.sqlalchemy_store import SqlAlchemyConversationStore


def _make_store(tmp_path: Path) -> SqlAlchemyConversationStore:
    db_uri = f"sqlite:///{tmp_path / 'huddles_store.db'}"
    return SqlAlchemyConversationStore(db_uri)


def _sample_huddle_state(
    mode: str = "forum",
    *,
    child_ids: list[str] | None = None,
) -> dict[str, object]:
    ids = child_ids or ["conv_child_1", "conv_child_2"]
    participants = [
        HuddleParticipant(
            id=f"p_{idx + 1}",
            child_session_id=cid,
            display_name=f"Claude Opus #{idx + 1}",
            harness="claude-native",
            model="claude-opus-4-7",
            order=idx,
            role="participant",
        )
        for idx, cid in enumerate(ids)
    ]
    return HuddleState(
        mode=mode, status="paused", max_rounds=10, participants=participants
    ).model_dump(mode="json")


class TestHuddleEntities:
    def test_indexed_display_names_distinguish_duplicate_models(self) -> None:
        names = assign_indexed_display_names(
            [
                ("claude-native", "claude-opus-4-7", None),
                ("claude-native", "claude-opus-4-7", None),
                ("codex-native", "gpt-5-codex", None),
                ("claude-native", "claude-opus-4-7", "Security Reviewer"),
            ]
        )
        assert names == [
            "Claude Opus 4 #1",
            "Claude Opus 4 #2",
            "GPT 5 Codex #1",
            "Security Reviewer",
        ]
        # A catalog-qualified id is named after the model, not its catalog; a
        # dotted version is not mistaken for a namespace.
        assert assign_indexed_display_names(
            [
                ("claude-native", "example_catalog.default.claude-sonnet-5-5[1m]", None),
                ("codex-native", "gpt-5.4", None),
                ("claude-native", "default", None),
            ]
        ) == ["Claude Sonnet 5 #1", "GPT 5.4 #1", "Claude Native #1"]

    def test_duplicate_custom_names_rejected_case_insensitively(self) -> None:
        with pytest.raises(ValueError, match="Duplicate participant display name"):
            assign_indexed_display_names(
                [
                    ("claude-native", "claude-opus-4-7", "Architect"),
                    ("codex-native", "gpt-5-codex", "architect"),
                ]
            )

    def test_sanitize_slug_and_competition_subdir_safety(self) -> None:
        slug_one = sanitize_huddle_slug("Claude Opus #1")
        slug_two = sanitize_huddle_slug("Claude Opus #1", {slug_one})
        assert slug_one == "claude-opus-1"
        assert slug_two == "claude-opus-1-2"
        rel = competition_subdir_relative("conv_abcdef123456", slug_one)
        assert rel == ".huddles/ef123456/claude-opus-1"

        with pytest.raises(ValueError, match="single safe directory name"):
            HuddleParticipant(
                id="p_1",
                display_name="Bad",
                harness="claude-native",
                model="claude-opus-4-7",
                order=0,
                workspace_subdir="../escape",
            )

    def test_validate_roster_mode_rules(self) -> None:
        debater_a = HuddleParticipant(
            id="p_1",
            display_name="Pro",
            harness="claude-native",
            model="claude-opus-4-7",
            order=0,
            role="debater",
            stance="Argue in favor",
        )
        debater_b = HuddleParticipant(
            id="p_2",
            display_name="Con",
            harness="codex-native",
            model="gpt-5-codex",
            order=1,
            role="debater",
        )
        judge = HuddleParticipant(
            id="p_3",
            display_name="Judge",
            harness="claude-native",
            model="claude-sonnet-4-6",
            order=2,
            role="judge",
        )
        validate_huddle_roster("debate", [debater_a, debater_b, judge])

        # More debaters are welcome; fewer than two, or no Judge, is not a debate.
        debater_c = debater_b.model_copy(update={"id": "p_4", "display_name": "Third", "order": 3})
        validate_huddle_roster("debate", [debater_a, debater_b, debater_c, judge])
        second_judge = judge.model_copy(update={"id": "p_5", "display_name": "Second Judge"})
        for roster in (
            [debater_a, debater_b],
            [debater_a, judge],
            [debater_a, debater_b, judge, second_judge],
        ):
            with pytest.raises(ValueError, match="at least 2 debaters and exactly 1 judge"):
                validate_huddle_roster("debate", roster)

        solo = HuddleParticipant(
            id="p_1",
            display_name="Solo",
            harness="claude-native",
            model="claude-opus-4-7",
            order=0,
            role="participant",
        )
        validate_huddle_roster("forum", [solo], allow_single_forum=True)
        with pytest.raises(ValueError, match="at least 2"):
            validate_huddle_roster("competition", [solo])

    def test_message_data_huddle_meta_round_trip_and_non_huddle_omission(self) -> None:
        plain = MessageData(
            role="assistant",
            content=[{"type": "output_text", "text": "Hello"}],
            agent="claude",
        )
        assert "huddle_meta" not in plain.model_dump(by_alias=True)

        meta = HuddleMessageMeta(
            participant_id="p_1",
            display_name="Claude Opus #1",
            harness="claude-native",
            model="claude-opus-4-7",
            role="judge",
            round=3,
            kind="verdict",
            child_session_id="conv_c1",
        )
        attributed = MessageData(
            role="assistant",
            content=[{"type": "output_text", "text": "Final ruling"}],
            agent="Claude Opus #1",
            huddle_meta=meta,
        )
        dumped = attributed.model_dump(by_alias=True)
        assert dumped["huddle_meta"]["kind"] == "verdict"
        parsed = parse_item_data("message", {**dumped, "agent": dumped.pop("model")})
        assert isinstance(parsed, MessageData)
        assert parsed.huddle_meta == meta


class TestHuddleStoreIsolationAndDissolution:
    def test_huddle_state_isolated_from_policy_session_state_and_todos(
        self, tmp_path: Path
    ) -> None:
        store = _make_store(tmp_path)
        conv = store.create_conversation(title="Auth Forum", agent_id=uuid4().hex)
        huddle_payload = _sample_huddle_state()
        assert store.set_huddle_state(conv.id, huddle_payload) is True

        # Policy writes (e.g. root cost approval) must never see or clobber huddle state.
        loaded = store.get_conversation(conv.id)
        assert loaded is not None
        assert loaded.session_state == {}
        assert loaded.huddle_state == huddle_payload

        store.set_session_state(conv.id, {"session_cost.ask_approved_usd": 1.25})
        store.set_session_todos(
            conv.id,
            [{"content": "Review PR", "status": "in_progress", "activeForm": "Reviewing PR"}],
        )

        after_policy = store.get_conversation(conv.id)
        assert after_policy is not None
        assert after_policy.session_state == {"session_cost.ask_approved_usd": 1.25}
        assert len(after_policy.session_todos) == 1
        assert after_policy.huddle_state == huddle_payload

        # Updating huddle state preserves policy state and todos.
        updated_payload = {**huddle_payload, "current_round": 4}
        assert store.set_huddle_state(conv.id, updated_payload) is True
        after_huddle = store.get_conversation(conv.id)
        assert after_huddle is not None
        assert after_huddle.session_state == {"session_cost.ask_approved_usd": 1.25}
        assert len(after_huddle.session_todos) == 1
        assert after_huddle.huddle_state is not None
        assert after_huddle.huddle_state["current_round"] == 4

    def test_newer_state_is_left_alone_and_unknown_fields_survive(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        store = _make_store(tmp_path)
        conv = store.create_conversation(title="Forum", agent_id=uuid4().hex)

        # A field this binary does not know is kept through its own rewrite.
        extended = {**_sample_huddle_state(), "added_later": {"k": 1}}
        extended["participants"][0]["added_later"] = "x"  # type: ignore[index]
        store.set_huddle_state(conv.id, extended)
        rewritten = store.update_huddle_state(
            conv.id, lambda raw: {**(raw or {}), "max_rounds": 3}
        )
        assert rewritten is not None
        assert rewritten["max_rounds"] == 3
        assert rewritten["added_later"] == {"k": 1}
        assert rewritten["participants"][0]["added_later"] == "x"

        # A newer layout is unreadable here: not shown, and not overwritten.
        newer = {**_sample_huddle_state(), "version": HUDDLE_STATE_VERSION + 1}
        with pytest.raises(ValueError, match="newer"):
            store.set_huddle_state(conv.id, newer)
        with monkeypatch.context() as newer_binary:
            newer_binary.setattr(huddle_entities, "HUDDLE_STATE_VERSION", HUDDLE_STATE_VERSION + 1)
            store.set_huddle_state(conv.id, newer)
        seen: list[object] = []
        assert store.update_huddle_state(conv.id, lambda raw: seen.append(raw)) is None
        assert seen == [None]
        loaded = store.get_conversation(conv.id)
        assert loaded is not None and loaded.huddle_state is None
        # A policy write still carries it through untouched.
        store.set_session_todos(conv.id, [])
        assert store.update_huddle_state(conv.id, lambda raw: seen.append(raw)) is None
        assert seen == [None, None]

    def test_status_shown_for_a_stored_state(self) -> None:
        state = HuddleState.model_validate(
            {**_sample_huddle_state("competition"), "status": "running"}
        )
        state.pending_participant_ids = ["p_1", "p_2"]
        assert state.speaking_participant_ids() == ["p_1", "p_2"]
        state.mode = "forum"
        assert state.speaking_participant_ids() == ["p_1"]

        # Running with a live claim reads as running; with none, as paused.
        now = 1_000_000
        stored = state.model_dump(mode="json")
        assert displayed_huddle_status(stored, now) == "paused"
        stored.update(loop_owner="host:1:abc", loop_heartbeat_at=now - 5)
        assert displayed_huddle_status(stored, now) == "running"
        stored["loop_heartbeat_at"] = now - HUDDLE_LOOP_LEASE_TTL_S - 1
        assert displayed_huddle_status(stored, now) == "paused"
        assert displayed_huddle_status({**stored, "status": "converged"}, now) == "converged"

    def test_fork_drops_huddle_labels_and_huddle_state(self, tmp_path: Path) -> None:
        store = _make_store(tmp_path)
        parent = store.create_conversation(
            title="Design Forum",
            agent_id=uuid4().hex,
            labels={
                HUDDLE_LABEL_KEY: "1",
                HUDDLE_MODE_LABEL_KEY: "forum",
                "custom_tag": "keep-me",
            },
        )
        store.set_huddle_state(parent.id, _sample_huddle_state())
        store.append(
            parent.id,
            [
                NewConversationItem(
                    type="message",
                    response_id="resp_1",
                    data=MessageData(
                        role="user",
                        content=[{"type": "input_text", "text": "Compare designs"}],
                        user_authored=True,
                    ),
                )
            ],
        )

        forked = store.fork_conversation(parent.id, title="Forked Regular")
        assert forked.huddle_state is None
        assert not (set(forked.labels) & HUDDLE_LABEL_KEYS)
        assert forked.labels.get("custom_tag") == "keep-me"

    @pytest.mark.asyncio
    async def test_forum_dissolution_to_single_survivor_matches_regular_session(
        self, tmp_path: Path
    ) -> None:
        store = _make_store(tmp_path)
        pin_key = pinned_label_key("user_alice")
        project_id = uuid4().hex
        agent_parent = uuid4().hex
        agent_1 = uuid4().hex
        agent_2 = uuid4().hex
        parent = store.create_conversation(
            title="API Auth Review",
            agent_id=agent_parent,
            project_id=project_id,
            labels={
                HUDDLE_LABEL_KEY: "1",
                HUDDLE_MODE_LABEL_KEY: "forum",
                pin_key: "1700000000",
            },
        )
        child_1 = store.create_conversation(
            title="Claude Opus #1",
            parent_conversation_id=parent.id,
            agent_id=agent_1,
            harness_override="claude-native",
            model_override="claude-opus-4-7",
            labels={
                HUDDLE_PARENT_ID_LABEL_KEY: parent.id,
                # Not a label any more; one left by an older layout still goes.
                "omnigent.huddle.participant_id": "p_1",
            },
        )
        child_2 = store.create_conversation(
            title="Codex #1",
            parent_conversation_id=parent.id,
            agent_id=agent_2,
            harness_override="codex-native",
            model_override="gpt-5-codex",
            labels={HUDDLE_PARENT_ID_LABEL_KEY: parent.id},
        )
        # Grandchild sub-agent spawned by survivor child_1 — its root_conversation_id must update.
        grandchild = store.create_conversation(
            title="researcher:auth",
            parent_conversation_id=child_1.id,
            agent_id=agent_1,
        )
        store.set_huddle_state(parent.id, _sample_huddle_state(child_ids=[child_1.id, child_2.id]))

        assert store.promote_huddle_survivor_metadata(parent.id, child_1.id) is True
        assert store.promote_huddle_survivor_conversation(parent.id, child_1.id) is True
        assert await store.delete_conversation(parent.id) is True

        # Parent and removed peer are gone; survivor and its sub-agent remain intact.
        assert store.get_conversation(parent.id) is None
        assert store.get_conversation(child_2.id) is None

        survivor = store.get_conversation(child_1.id)
        assert survivor is not None
        assert survivor.kind == "default"
        assert survivor.parent_conversation_id is None
        assert survivor.root_conversation_id == child_1.id
        assert survivor.title == "API Auth Review"
        assert survivor.project_id == project_id
        assert survivor.labels.get(pin_key) == "1700000000"
        assert not [key for key in survivor.labels if key.startswith(HUDDLE_LABEL_KEY)]
        assert survivor.huddle_state is None
        assert survivor.harness_override == "claude-native"
        assert survivor.model_override == "claude-opus-4-7"

        reloaded_grandchild = store.get_conversation(grandchild.id)
        assert reloaded_grandchild is not None
        assert reloaded_grandchild.parent_conversation_id == child_1.id
        assert reloaded_grandchild.root_conversation_id == child_1.id


class TestFeatureFlagAndRecoveryExemption:
    def test_huddles_flag_defaults_off_and_toggles_cleanly(self) -> None:
        default_flags = resolve_feature_flags({FEATURES_ENV_VAR: ""})
        assert default_flags.enabled(Feature.HUDDLES) is False

        enabled_flags = resolve_feature_flags({FEATURES_ENV_VAR: "huddles"})
        assert enabled_flags.enabled(Feature.HUDDLES) is True

        disabled_again = resolve_feature_flags({FEATURES_ENV_VAR: "-huddles"})
        assert disabled_again.enabled(Feature.HUDDLES) is False

    def test_host_recovery_exempts_huddle_children_only(self) -> None:
        regular_child = Conversation(
            id="conv_sub",
            created_at=1,
            updated_at=1,
            root_conversation_id="conv_parent",
            parent_conversation_id="conv_parent",
            kind="sub_agent",
        )
        huddle_child = Conversation(
            id="conv_hc",
            created_at=1,
            updated_at=1,
            root_conversation_id="conv_huddle",
            parent_conversation_id="conv_huddle",
            kind="sub_agent",
            labels={HUDDLE_PARENT_ID_LABEL_KEY: "conv_huddle"},
        )
        top_level = Conversation(
            id="conv_top",
            created_at=1,
            updated_at=1,
            root_conversation_id="conv_top",
        )
        assert _is_non_huddle_child(regular_child) is True
        assert _is_non_huddle_child(huddle_child) is False
        assert _is_non_huddle_child(top_level) is False

"""Unit tests for Phase 2 Huddles framework instructions, signal parsers, and context relay."""

from __future__ import annotations

import pytest

from omnigent.entities import (
    ConversationItem,
    HuddleMessageMeta,
    HuddleParticipant,
    HuddleState,
    MessageData,
)
from omnigent.server.huddles.protocol import (
    build_huddle_framework_instruction,
    compose_huddle_framework_instructions,
    format_huddle_turn_input,
    instructions_digest,
    is_pass_response,
    parse_verdict_response,
    select_relay_items,
)


def _user_item(pos: int, text: str) -> ConversationItem:
    return ConversationItem(
        id=f"item_u_{pos}",
        created_at=100 + pos,
        type="message",
        status="completed",
        response_id=f"resp_{pos}",
        data=MessageData(
            role="user",
            content=[{"type": "input_text", "text": text}],
            user_authored=True,
        ),
    )


def _agent_item(
    pos: int,
    participant: HuddleParticipant,
    text: str,
    *,
    round_number: int = 1,
    kind: str = "response",
) -> ConversationItem:
    return ConversationItem(
        id=f"item_a_{pos}",
        created_at=100 + pos,
        type="message",
        status="completed",
        response_id=f"resp_{pos}",
        data=MessageData(
            role="assistant",
            content=[{"type": "output_text", "text": text}],
            agent=participant.display_name,
            huddle_meta=HuddleMessageMeta(
                participant_id=participant.id,
                display_name=participant.display_name,
                harness=participant.harness,
                model=participant.model,
                role=participant.role,
                stance=participant.stance,
                round=round_number,
                kind=kind,
                child_session_id=participant.child_session_id or "conv_child",
            ),
        ),
    )


class TestSignalParsers:
    @pytest.mark.parametrize(
        "raw",
        [
            "[PASS]",
            "[pass]",
            "  [Pass]  ",
            "**[PASS]**",
            "`[PASS]`",
            "[PASS].",
            "Nothing to add. [PASS]",
            "I agree with the plan.\n\n[PASS]",
            "[PASS]\nNothing further from me.",
        ],
    )
    def test_strict_pass_matches_standalone_tokens(self, raw: str) -> None:
        assert is_pass_response(raw) is True

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "We should pass this header through.",
            "All tests pass now.",
            "[PASS] Actually, one more thing: check nullability.",
            "I'll [PASS] on refactoring the parser today.",
            "All 12 tests [PASS]",
            "Here is the fix:\n```py\nprint(1)\n```\n[PASS]",
            "A long substantive answer. " * 20 + "\n[PASS]",
        ],
    )
    def test_strict_pass_rejects_prose_false_positives(self, raw: str) -> None:
        assert is_pass_response(raw) is False

    def test_parse_verdict_extracts_and_cleans_marker(self) -> None:
        is_verdict, cleaned = parse_verdict_response(
            "[VERDICT]\nDebater 1 wins due to stronger benchmarks."
        )
        assert is_verdict is True
        assert cleaned == "Debater 1 wins due to stronger benchmarks."

        is_verdict_md, cleaned_md = parse_verdict_response(
            "## **[verdict]**: Side B is more compelling."
        )
        assert is_verdict_md is True
        assert cleaned_md == "Side B is more compelling."

    def test_parse_verdict_ignores_prose_unless_forced(self) -> None:
        is_verdict, text = parse_verdict_response(
            "Good opening round. The final verdict will depend on latency numbers."
        )
        assert is_verdict is False
        assert "latency numbers" in text

        forced_verdict, forced_text = parse_verdict_response(
            "Side A wins on reliability.",
            force_verdict=True,
        )
        assert forced_verdict is True
        assert forced_text == "Side A wins on reliability."


class TestFrameworkInstructionsAndRelay:
    def test_competition_instruction_scopes_writes_to_assigned_subdir(self) -> None:
        p1 = HuddleParticipant(
            id="p_1",
            child_session_id="conv_c1",
            display_name="Claude Opus #1",
            harness="claude-native",
            model="claude-opus-4-7",
            order=0,
            workspace_subdir="claude-opus-1",
        )
        p2 = HuddleParticipant(
            id="p_2",
            child_session_id="conv_c2",
            display_name="Codex #1",
            harness="codex-native",
            model="gpt-5-codex",
            order=1,
            workspace_subdir="codex-1",
        )
        state = HuddleState(mode="competition", participants=[p1, p2])
        instruction = build_huddle_framework_instruction(
            state,
            p1,
            huddle_id="conv_1234abcd",
            workspace_root="/tmp/repo",
        )
        assert "/tmp/repo/.huddles/1234abcd/claude-opus-1/" in instruction
        assert "never modify files outside your dedicated directory" in instruction
        assert "[PASS]" in instruction

        composed = compose_huddle_framework_instructions(
            state,
            p1,
            huddle_id="conv_1234abcd",
            workspace_root="/tmp/repo",
        )
        assert "Huddle mode: Competition." in composed
        # The rules end with when they stop applying, for a session that outlives the huddle.
        assert composed.rstrip().endswith("answer normally and ignore them.")

    def test_debate_instructions_include_optional_stance_and_judge_protocol(self) -> None:
        d1 = HuddleParticipant(
            id="p_1",
            child_session_id="conv_c1",
            display_name="Pro Monolith",
            harness="claude-native",
            model="claude-opus-4-7",
            order=0,
            role="debater",
            stance="Argue for a modular monolith",
        )
        d2 = HuddleParticipant(
            id="p_2",
            child_session_id="conv_c2",
            display_name="Pro Microservices",
            harness="codex-native",
            model="gpt-5-codex",
            order=1,
            role="debater",
            stance=None,
        )
        judge = HuddleParticipant(
            id="p_3",
            child_session_id="conv_c3",
            display_name="Chief Judge",
            harness="claude-native",
            model="claude-sonnet-4-6",
            order=2,
            role="judge",
        )
        state = HuddleState(mode="debate", participants=[d1, d2, judge])

        d1_inst = build_huddle_framework_instruction(state, d1, huddle_id="conv_d1")
        d2_inst = build_huddle_framework_instruction(state, d2, huddle_id="conv_d1")
        judge_inst = build_huddle_framework_instruction(state, judge, huddle_id="conv_d1")

        assert "Argue for a modular monolith" in d1_inst
        assert "distinct from the other debaters" in d2_inst
        assert "[VERDICT]" in judge_inst

        # A stance edit changes the debater's instructions, so they are sent again.
        before = compose_huddle_framework_instructions(state, d1, huddle_id="conv_d1")
        d1.stance = "Argue for microservices"
        after = compose_huddle_framework_instructions(state, d1, huddle_id="conv_d1")
        assert instructions_digest(before) != instructions_digest(after)

        forced = compose_huddle_framework_instructions(
            state, judge, huddle_id="conv_d1", force_verdict=True
        )
        assert "Conclude the debate now" in forced

    def test_incremental_relay_skips_already_seen_and_self_messages(self) -> None:
        p1 = HuddleParticipant(
            id="p_1",
            child_session_id="conv_c1",
            display_name="Claude Opus #1",
            harness="claude-native",
            model="claude-opus-4-7",
            order=0,
            last_relayed_item_position=1,
        )
        p2 = HuddleParticipant(
            id="p_2",
            child_session_id="conv_c2",
            display_name="Codex #1",
            harness="codex-native",
            model="gpt-5-codex",
            order=1,
        )
        state = HuddleState(mode="forum", participants=[p1, p2])
        items = [
            _user_item(0, "How should we design auth?"),
            _agent_item(1, p1, "Use OAuth2 + PKCE."),
            _agent_item(2, p2, "Agreed; also rotate refresh tokens."),
            _agent_item(3, p1, "My own message should be skipped."),
            _agent_item(4, p2, "Transient failure", kind="error"),
        ]

        relay, cursor = select_relay_items(state, p1, items, round_number=2)
        prompt = format_huddle_turn_input(
            state,
            p1,
            relay,
            huddle_id="conv_huddle_0001",
            round_number=2,
        )
        assert cursor == 4
        assert "How should we design auth?" not in prompt
        assert "Use OAuth2 + PKCE." not in prompt
        assert "My own message should be skipped." not in prompt
        assert "Transient failure" not in prompt
        assert "Codex #1 · Round 1" in prompt
        assert "rotate refresh tokens" in prompt
        # The protocol travels as framework instructions, not in the turn cue.
        assert "[PASS]" not in prompt.split("Round 2:")[-1]

    def test_competition_round_is_blind_and_peers_are_relayed_next_round(self) -> None:
        p1 = HuddleParticipant(
            id="p_1",
            child_session_id="conv_c1",
            display_name="Alpha",
            harness="claude-native",
            model="claude-opus-4-7",
            order=0,
            workspace_subdir="alpha",
            last_relayed_item_position=0,
        )
        p2 = HuddleParticipant(
            id="p_2",
            child_session_id="conv_c2",
            display_name="Beta",
            harness="codex-native",
            model="gpt-5-codex",
            order=1,
            workspace_subdir="beta",
        )
        state = HuddleState(mode="competition", participants=[p1, p2])
        items = [
            _user_item(0, "Build a ring buffer."),
            _agent_item(1, p1, "Alpha round 1"),
            _agent_item(2, p2, "Beta round 1"),
            # Beta finished round 2 before a pause; Alpha is asked again.
            _agent_item(3, p2, "Beta round 2", round_number=2),
        ]

        relay, cursor = select_relay_items(state, p1, items, round_number=2)
        prompt = format_huddle_turn_input(
            state, p1, relay, huddle_id="conv_huddle_0001", round_number=2
        )
        assert "Beta round 1" in prompt
        assert "Beta round 2" not in prompt
        assert cursor == 2

        p1.last_relayed_item_position = cursor
        relay_next, cursor_next = select_relay_items(state, p1, items, round_number=3)
        assert [item.id for item in relay_next] == ["item_a_3"]
        assert cursor_next == 3

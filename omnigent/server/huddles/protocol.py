"""Framework-owned instructions, signal parsers, and context relay for Huddles."""

from __future__ import annotations

import hashlib
import re
from collections.abc import Sequence

from omnigent.entities import (
    ConversationItem,
    HuddleParticipant,
    HuddleState,
    MessageData,
    competition_subdir_relative,
)

HUDDLE_PASS_TOKEN = "[PASS]"
HUDDLE_VERDICT_TOKEN = "[VERDICT]"

# A standalone [PASS] token (case-insensitive), allowing harmless markdown
# wrappers (`[PASS]`, **[PASS]**) and trailing punctuation.
_PASS_TOKEN = r"[`*_~]*\s*\[\s*pass\s*\]\s*[`*_~]*[.!]?"
# Leading form: alone on the first line, so "[PASS] Actually, one more thing"
# stays a substantive turn.
_LEADING_PASS_RE = re.compile(rf"^\s*{_PASS_TOKEN}[ \t]*(?:\n|$)", re.IGNORECASE)
# Trailing form: on its own line or after a finished sentence, so prose such as
# "all tests [PASS]" is not read as the signal.
_TRAILING_PASS_RE = re.compile(
    rf"(?:^|(?<=\n)|(?<=[.!?:;]\s)|(?<=[.!?:;]\s\s)){_PASS_TOKEN}\s*$", re.IGNORECASE
)
# Words an agent may add around the token and still be passing, e.g.
# "Nothing to add. [PASS]"; anything longer counts as a substantive turn.
_PASS_REMAINDER_MAX_CHARS = 200

# Matches a standalone [VERDICT] marker (optionally markdown-wrapped) anywhere
# on a line boundary so prose like "the verdict is unclear" never false-matches.
_VERDICT_MARKER_RE = re.compile(
    r"(?:^|\n)\s*(?:#{1,6}\s*)?(?:[`*_~]*)\s*\[\s*verdict\s*\]\s*(?:[`*_~]*)\s*:?\s*",
    re.IGNORECASE,
)


# A participant's session outlives the huddle (a picked winner, or the last
# agent of a dissolved Forum), so the rules say when they stop applying.
_HUDDLE_SCOPE_INSTRUCTION = (
    "These huddle rules apply only to turns that carry a `Round N` cue. When you are "
    "messaged without one, the huddle is over for you: answer normally and ignore them."
)


def extract_message_text(item: ConversationItem) -> str:
    """Extract plain text from a committed ``ConversationItem`` message."""
    if item.type != "message" or not isinstance(item.data, MessageData):
        return ""
    parts: list[str] = []
    for block in item.data.content:
        if not isinstance(block, dict):
            continue
        block_type = block.get("type")
        text = block.get("text")
        if block_type in {"input_text", "output_text", "text"} and isinstance(text, str):
            parts.append(text)
    return "\n".join(parts).strip()


def is_pass_response(text: str) -> bool:
    """
    Whether *text* is the ``[PASS]`` signal rather than a substantive turn.

    The token must stand alone at the start or end of the response, and
    whatever surrounds it must be a short remark with no code block.
    """
    if not text or not text.strip():
        return False
    for pattern in (_LEADING_PASS_RE, _TRAILING_PASS_RE):
        match = pattern.search(text)
        if match is None:
            continue
        remainder = (text[: match.start()] + text[match.end() :]).strip()
        if len(remainder) <= _PASS_REMAINDER_MAX_CHARS and "```" not in remainder:
            return True
    return False


def parse_verdict_response(text: str, *, force_verdict: bool = False) -> tuple[bool, str]:
    """
    Detect whether a Judge response concludes the debate and strip the raw tag.

    :param text: Raw text emitted by the Judge.
    :param force_verdict: When ``True`` (Call Verdict or final max round), treat
        the response as a final verdict even if the Judge omitted ``[VERDICT]``.
    :returns: ``(is_verdict, cleaned_text)``.
    """
    stripped = text.strip()
    match = _VERDICT_MARKER_RE.search(stripped)
    if match is None:
        return (force_verdict, stripped)
    cleaned = _VERDICT_MARKER_RE.sub("\n", stripped, count=1).strip()
    return (True, cleaned or stripped)


def build_huddle_framework_instruction(
    state: HuddleState,
    participant: HuddleParticipant,
    *,
    huddle_id: str,
    workspace_root: str | None = None,
) -> str:
    """Build the canonical additive framework instruction for one huddle participant."""
    peers = [other for other in state.active_participants() if other.id != participant.id]
    peer_summary = (
        ", ".join(
            f"{peer.display_name} ({peer.harness}/{peer.model}"
            + (f", role={peer.role}" if state.mode == "debate" else "")
            + ")"
            for peer in peers
        )
        or "none"
    )

    if state.mode == "forum":
        workspace_note = (
            f"All participants share the workspace directory `{workspace_root}` as collaborators."
            if workspace_root
            else "All participants collaborate in the shared session workspace."
        )
        return (
            f"Huddle mode: Multi AI Forum.\n"
            f'Your name in this forum is "{participant.display_name}" '
            f"({participant.harness} / {participant.model}).\n"
            f"Other participants: {peer_summary}.\n"
            f"{workspace_note}\n"
            f"Respond constructively to the user and your fellow agents, building on prior "
            f"contributions without repeating settled points.\n"
            f"Convergence protocol: If you have nothing substantive left to add and agree "
            f"the discussion can conclude, reply with ONLY `{HUDDLE_PASS_TOKEN}` (no other text)."
        )

    if state.mode == "competition":
        subdir_rel = (
            competition_subdir_relative(huddle_id, participant.workspace_subdir)
            if participant.workspace_subdir
            else None
        )
        if workspace_root and subdir_rel:
            target_dir = f"{workspace_root.rstrip('/')}/{subdir_rel}/"
            subdir_note = (
                f"Your dedicated output directory is `{target_dir}`. "
                "Keep all file creations and edits strictly inside your dedicated directory; "
                f"you may read files from `{workspace_root}` for context, but never modify files "
                "outside your dedicated directory."
            )
        elif subdir_rel:
            subdir_note = (
                "Keep all file creations and edits strictly inside your dedicated subdirectory "
                f"`{subdir_rel}/`."
            )
        else:
            subdir_note = "Keep your solution self-contained and clearly structured."
        return (
            "Huddle mode: Competition.\n"
            f'Your name in this competition is "{participant.display_name}" '
            f"({participant.harness} / {participant.model}).\n"
            f"Competing peers: {peer_summary}.\n"
            f"{subdir_note}\n"
            "In Round 1 you work independently. In subsequent rounds you will see every "
            "competitor's previous-round response and should refine, strengthen, or defend "
            "your own solution.\n"
            "Convergence protocol: If your solution needs no further improvements and you have "
            f"nothing new to add, reply with ONLY `{HUDDLE_PASS_TOKEN}` (no other text)."
        )

    # Debate mode
    if participant.role == "judge":
        return (
            "Huddle mode: Debate (Judge).\n"
            f'Your name is "{participant.display_name}" '
            f"({participant.harness} / {participant.model}).\n"
            f"You are the designated Judge moderating the debate between: {peer_summary}.\n"
            "After the debaters finish a round, provide brief, impartial commentary noting "
            "strong points, weak points, and what they should address next.\n"
            "Verdict protocol: When the arguments have sufficiently converged or a clear winner "
            "emerges (or when asked for the final verdict), start your response with "
            f"`{HUDDLE_VERDICT_TOKEN}` followed by a structured Final Verdict declaring your "
            "ruling and rationale."
        )

    stance_line = (
        f"Your assigned stance/position is: {participant.stance}."
        if participant.stance
        else (
            "Adopt a clear, well-reasoned position of your own on the user's topic, distinct "
            "from the other debaters'."
        )
    )
    return (
        f"Huddle mode: Debate (Debater).\n"
        f'Your name is "{participant.display_name}" '
        f"({participant.harness} / {participant.model}).\n"
        f"Other participants: {peer_summary}.\n"
        f"{stance_line}\n"
        f"Present focused arguments, directly address the other debaters' points, and follow the "
        f"Judge's round direction."
    )


def select_relay_items(
    state: HuddleState,
    participant: HuddleParticipant,
    parent_items: Sequence[ConversationItem],
    *,
    round_number: int,
) -> tuple[list[ConversationItem], int]:
    """
    Pick the parent timeline items *participant* has not been shown yet.

    *parent_items* must be the complete timeline in order, so an index is a
    stable position. In Competition, peers' responses from *round_number* are
    held back (the round is blind) and the returned cursor stops just before
    the first one, so the next round still relays them.

    :returns: The items to relay and the participant's new relay cursor.
    """
    selected: list[ConversationItem] = []
    cursor = len(parent_items) - 1
    for item_index, item in enumerate(parent_items):
        if item_index <= participant.last_relayed_item_position:
            continue
        if item.type != "message" or not isinstance(item.data, MessageData):
            continue
        meta = item.data.huddle_meta
        if meta is not None and state.mode == "competition" and meta.round >= round_number:
            cursor = item_index - 1
            break
        if meta is not None and (meta.participant_id == participant.id or meta.kind == "error"):
            continue
        selected.append(item)
    return selected, max(cursor, participant.last_relayed_item_position)


def format_huddle_turn_input(
    state: HuddleState,
    participant: HuddleParticipant,
    relay_items: Sequence[ConversationItem],
    *,
    huddle_id: str,
    round_number: int,
    force_verdict: bool = False,
) -> str:
    """
    Build the turn input for *participant* from the items picked for relay.

    Carries only the discussion and whose turn it is; the mode rules and the
    ``[PASS]`` / ``[VERDICT]`` protocols travel as framework instructions.
    """
    sections: list[str] = []

    relayed_lines: list[str] = []
    for item in relay_items:
        if not isinstance(item.data, MessageData):
            continue
        text = extract_message_text(item)
        if not text:
            continue
        if item.data.role == "user":
            relayed_lines.append(f"[User]:\n{text}")
            continue

        meta = item.data.huddle_meta
        if meta is None:
            relayed_lines.append(f"[Assistant]:\n{text}")
            continue
        if meta.kind == "pass":
            relayed_lines.append(f"[{meta.display_name} — Round {meta.round}]: [PASS]")
            continue

        header_bits = [meta.display_name]
        if state.mode == "debate":
            header_bits.append("Judge" if meta.role == "judge" else "Debater")
            if meta.stance:
                header_bits.append(f"Stance: {meta.stance}")
        elif state.mode == "competition":
            peer = state.participant_by_id(meta.participant_id)
            if peer and peer.workspace_subdir:
                header_bits.append(
                    f"Dir: {competition_subdir_relative(huddle_id, peer.workspace_subdir)}"
                )
        header_bits.append(f"Round {meta.round}")
        relayed_lines.append(f"[{' · '.join(header_bits)}]:\n{text}")

    if relayed_lines:
        sections.append("\n\n".join(relayed_lines))

    name = participant.display_name
    if state.mode == "debate" and participant.role == "judge":
        if force_verdict:
            sections.append(f'Round {round_number}: "{name}", the Final Verdict is requested now.')
        else:
            sections.append(f'Round {round_number}: it is the Judge\'s turn, "{name}".')
    elif state.mode == "competition":
        sections.append(f'Round {round_number}: your turn, "{name}".')
    else:
        sections.append(f'Round {round_number}: it is your turn, "{name}".')

    return "\n\n".join(sections)


def compose_huddle_framework_instructions(
    state: HuddleState,
    participant: HuddleParticipant,
    *,
    huddle_id: str,
    workspace_root: str | None = None,
    force_verdict: bool = False,
) -> str:
    """
    Compose the framework-owned instructions for one participant turn.

    The text is ordered by ``omnigent.runtime.prompt`` like every other
    framework instruction; the caller only transports the result.
    """
    from omnigent.runtime.prompt import append_framework_instructions

    instructions = [
        build_huddle_framework_instruction(
            state,
            participant,
            huddle_id=huddle_id,
            workspace_root=workspace_root,
        )
    ]
    if force_verdict:
        instructions.append(
            f"Conclude the debate now: start your response with `{HUDDLE_VERDICT_TOKEN}` "
            "and deliver your Final Verdict."
        )
    instructions.append(_HUDDLE_SCOPE_INSTRUCTION)
    return append_framework_instructions(None, instructions) or ""


def instructions_digest(instructions: str) -> str:
    """A short stable digest used to tell when a participant's instructions changed."""
    return hashlib.sha256(instructions.encode("utf-8")).hexdigest()[:16]

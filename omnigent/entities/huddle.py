"""Domain entities and validation helpers for Multi-AI Huddles."""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

HuddleMode = Literal["forum", "competition", "debate"]
HuddleStatus = Literal[
    "idle",
    "running",
    "paused",
    "converged",
    "verdict_reached",
    "max_rounds_reached",
    "failed",
    # A Forum being turned into its last participant's regular session.
    "dissolving",
]
HuddleRole = Literal["participant", "debater", "judge"]
HuddleMessageKind = Literal["response", "pass", "judge_note", "verdict", "error"]

# A backstop against a run that never converges, not a setting the UI offers;
# the API still accepts a lower value per huddle.
DEFAULT_HUDDLE_MAX_ROUNDS = 100
MIN_HUDDLE_MAX_ROUNDS = 1
MAX_HUDDLE_MAX_ROUNDS = 100
MAX_HUDDLE_PARTICIPANTS = 12
HUDDLE_SUBDIR_ROOT = ".huddles"
# Shown for a participant that runs on its harness's default model.
HUDDLE_DEFAULT_MODEL = "default"
# The newest state layout this binary writes; a newer one is left untouched.
HUDDLE_STATE_VERSION = 1
# A loop's claim older than this is from a process that died.
HUDDLE_LOOP_LEASE_TTL_S = 90

_SLUG_INVALID_CHARS_RE = re.compile(r"[^a-z0-9]+")
_SAFE_SUBDIR_SEGMENT_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_MODEL_NAMESPACE_RE = re.compile(r"^[a-z_][a-z0-9_]*\.[a-z_][a-z0-9_]*\.(?=.)", re.IGNORECASE)
_MODEL_SUFFIX_RE = re.compile(r"\[[^\]]*\]$")
# Name parts written in capitals: an acronym, or a letter-and-digit series name.
_UPPERCASE_TOKEN_RE = re.compile(r"^(?:gpt|ai|o\d)$", re.IGNORECASE)


class HuddleParticipant(BaseModel):
    """Persisted metadata for a single agent participating in a Huddle."""

    # Fields written by a newer binary survive a rewrite by this one.
    model_config = ConfigDict(extra="allow")

    id: str
    child_session_id: str | None = None
    agent_id: str | None = None
    display_name: str
    harness: str
    model: str
    order: int = Field(ge=0)
    role: HuddleRole = "participant"
    stance: str | None = None
    workspace_subdir: str | None = None
    active: bool = True
    # Sitting out: skipped by the rounds until resumed, its session and place kept.
    paused: bool = False
    # Its latest turn in this run was a ``[PASS]``.
    passed: bool = False
    last_relayed_item_position: int = Field(default=-1, ge=-1)
    # Digest of the framework instruction last delivered to this participant.
    instructions_digest: str | None = None

    @field_validator("display_name", "harness", "model")
    @classmethod
    def require_non_empty(cls, value: str) -> str:
        stripped = value.strip()
        if not stripped:
            raise ValueError("must be non-empty")
        return stripped

    @field_validator("stance")
    @classmethod
    def normalize_stance(cls, value: str | None) -> str | None:
        if value is None:
            return None
        stripped = value.strip()
        return stripped or None

    @field_validator("workspace_subdir")
    @classmethod
    def validate_workspace_subdir(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if "/" in value or "\\" in value or ".." in value:
            raise ValueError("workspace_subdir must be a single safe directory name")
        if not _SAFE_SUBDIR_SEGMENT_RE.match(value):
            raise ValueError("workspace_subdir must match [a-z0-9][a-z0-9_-]{0,63}")
        return value


class HuddleState(BaseModel):
    """Server-owned huddle orchestration state stored under ``_HUDDLE_STATE_KEY``."""

    model_config = ConfigDict(extra="allow")

    version: int = HUDDLE_STATE_VERSION
    # Bumped on every write so a multi-step edit can detect a concurrent change.
    revision: int = Field(default=0, ge=0)
    mode: HuddleMode
    status: HuddleStatus = "idle"
    max_rounds: int = Field(
        default=DEFAULT_HUDDLE_MAX_ROUNDS,
        ge=MIN_HUDDLE_MAX_ROUNDS,
        le=MAX_HUDDLE_MAX_ROUNDS,
    )
    current_round: int = Field(default=0, ge=0)
    # Round counter value when the latest user message started this run;
    # ``max_rounds`` bounds the rounds since then.
    run_start_round: int = Field(default=0, ge=0)
    # Speakers still owed a turn in ``current_round``, in speaking order.
    pending_participant_ids: list[str] = Field(default_factory=list)
    # Debate: the next turn is the Judge's forced Final Verdict.
    verdict_requested: bool = False
    winner_participant_id: str | None = None
    # ``dissolving``: the participant session that becomes the regular session.
    survivor_session_id: str | None = None
    last_error: str | None = None
    # Which server process drives the loop and when it last proved it is alive.
    loop_owner: str | None = None
    loop_heartbeat_at: int | None = None
    participants: list[HuddleParticipant] = Field(default_factory=list)

    def rounds_used_in_run(self) -> int:
        """Rounds started since the latest user message."""
        return max(0, self.current_round - self.run_start_round)

    def active_participants(self) -> list[HuddleParticipant]:
        """Return the participants taking part in rounds, sorted by configured order."""
        return sorted(
            (
                participant
                for participant in self.participants
                if participant.active and not participant.paused
            ),
            key=lambda participant: (participant.order, participant.id),
        )

    def speaking_participant_ids(self) -> list[str]:
        """Who has the floor: every pending competitor, else the next speaker."""
        if self.status != "running":
            return []
        if self.mode == "competition":
            return list(self.pending_participant_ids)
        return self.pending_participant_ids[:1]

    def participant_by_id(self, participant_id: str) -> HuddleParticipant | None:
        """Look up a participant by its stable huddle-local ID."""
        for participant in self.participants:
            if participant.id == participant_id:
                return participant
        return None


class HuddleMessageMeta(BaseModel):
    """Additive attribution metadata carried on huddle timeline ``MessageData`` items."""

    participant_id: str
    display_name: str
    harness: str
    model: str
    role: HuddleRole = "participant"
    stance: str | None = None
    round: int = Field(ge=1)
    kind: HuddleMessageKind = "response"
    child_session_id: str
    child_item_id: str | None = None


def validate_huddle_state(raw: object) -> dict[str, Any]:
    """Validate and normalize a raw huddle state mapping for persistence."""
    if not isinstance(raw, dict):
        raise ValueError("huddle_state must be a dict")
    parsed = HuddleState.model_validate(raw)
    if parsed.version > HUDDLE_STATE_VERSION:
        raise ValueError(f"huddle_state version {parsed.version} is newer than this server")
    return parsed.model_dump(mode="json")


def huddle_lease_is_stale(loop_owner: str | None, heartbeat_at: object, now: int) -> bool:
    """Whether a running huddle's loop stopped renewing its claim."""
    return (
        loop_owner is None
        or not isinstance(heartbeat_at, int)
        or now - heartbeat_at > HUDDLE_LOOP_LEASE_TTL_S
    )


def displayed_huddle_status(state: dict[str, Any], now: int) -> str:
    """The status to show for a stored state: a huddle nothing drives reads as paused."""
    status = str(state.get("status"))
    if status == "running" and huddle_lease_is_stale(
        state.get("loop_owner"), state.get("loop_heartbeat_at"), now
    ):
        return "paused"
    return status


def sanitize_huddle_slug(
    label: str, existing_slugs: set[str] | frozenset[str] = frozenset()
) -> str:
    """Turn a participant label into a unique, path-safe directory segment."""
    base = _SLUG_INVALID_CHARS_RE.sub("-", label.lower()).strip("-")
    if not base:
        base = "agent"
    base = base[:56].rstrip("-") or "agent"
    if base not in existing_slugs:
        return base
    suffix = 2
    while True:
        candidate = f"{base[:50].rstrip('-')}-{suffix}"
        if candidate not in existing_slugs:
            return candidate
        suffix += 1


def competition_subdir_relative(huddle_id: str, slug: str) -> str:
    """Return the relative subdirectory path inside the workspace for a competitor."""
    if not _SAFE_SUBDIR_SEGMENT_RE.match(slug):
        raise ValueError(f"unsafe competition slug: {slug!r}")
    short_id = _SLUG_INVALID_CHARS_RE.sub("", huddle_id.lower())[-8:] or "huddle"
    return f"{HUDDLE_SUBDIR_ROOT}/{short_id}/{slug}"


def format_model_base_name(harness: str, model: str) -> str:
    """Build a concise human-readable base label from a ``(harness, model)`` pair."""
    named_model = model.strip() if model.strip() != HUDDLE_DEFAULT_MODEL else ""
    raw = named_model or harness.strip() or "Agent"
    if "/" in raw:
        raw = raw.rsplit("/", 1)[-1]
    # ``catalog.schema.claude-sonnet-5-5[1m]`` names a Claude Sonnet, not its catalog.
    raw = _MODEL_SUFFIX_RE.sub("", _MODEL_NAMESPACE_RE.sub("", raw))
    tokens = [part for part in re.split(r"[-_\s]+", raw) if part]
    if not tokens:
        return "Agent"
    formatted: list[str] = []
    for token in tokens[:3]:
        if _UPPERCASE_TOKEN_RE.match(token):
            formatted.append(token.upper())
        elif token[0].isdigit():
            formatted.append(token)
        else:
            formatted.append(token.capitalize())
    return " ".join(formatted)


def assign_indexed_display_names(
    specs: Sequence[tuple[str, str, str | None]],
) -> list[str]:
    """
    Resolve display names for ``(harness, model, requested_name)`` tuples.

    Unset names receive descriptive indexed labels (e.g., ``"Claude Opus #1"``,
    ``"Claude Opus #2"``) so duplicate models are always clearly distinguishable.
    Explicit custom names are preserved verbatim (trimmed) and checked for
    case-insensitive uniqueness.
    """
    counters: dict[str, int] = {}
    used_lower: set[str] = set()
    resolved: list[str] = []

    for harness, model, requested in specs:
        if requested is not None and requested.strip():
            name = requested.strip()
            if name.lower() in used_lower:
                raise ValueError(f"Duplicate participant display name: {name!r}")
            used_lower.add(name.lower())
            resolved.append(name)
            continue

        base = format_model_base_name(harness, model)
        count = counters.get(base.lower(), 0) + 1
        while True:
            candidate = f"{base} #{count}"
            if candidate.lower() not in used_lower:
                counters[base.lower()] = count
                used_lower.add(candidate.lower())
                resolved.append(candidate)
                break
            count += 1
    return resolved


def validate_huddle_roster(
    mode: HuddleMode,
    participants: Sequence[HuddleParticipant],
    *,
    allow_single_forum: bool = False,
) -> None:
    """Validate mode-specific roster count, role, and uniqueness invariants."""
    active = [participant for participant in participants if participant.active]
    if len(active) > MAX_HUDDLE_PARTICIPANTS:
        raise ValueError(
            f"A huddle supports at most {MAX_HUDDLE_PARTICIPANTS} active participants"
        )

    seen_names: set[str] = set()
    for participant in active:
        key = participant.display_name.strip().lower()
        if key in seen_names:
            raise ValueError(f"Duplicate participant display name: {participant.display_name!r}")
        seen_names.add(key)

    if mode == "debate":
        judges = [participant for participant in active if participant.role == "judge"]
        debaters = [participant for participant in active if participant.role == "debater"]
        if len(judges) != 1 or len(debaters) < 2 or len(judges) + len(debaters) != len(active):
            raise ValueError("Debate requires at least 2 debaters and exactly 1 judge")
    elif mode == "competition":
        if len(active) < 2:
            raise ValueError("Competition requires at least 2 active participants")
        if any(participant.role != "participant" for participant in active):
            raise ValueError("Competition participants must have role 'participant'")
    else:
        min_count = 1 if allow_single_forum else 2
        if len(active) < min_count:
            raise ValueError(f"Forum requires at least {min_count} active participants")
        if any(participant.role != "participant" for participant in active):
            raise ValueError("Forum participants must have role 'participant'")

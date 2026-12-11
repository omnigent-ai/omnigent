"""Small, shared contracts for project tickets and their append-only activity."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Annotated, Any, Literal
from urllib.parse import SplitResult, urlsplit, urlunsplit

from pydantic import BaseModel, ConfigDict, Field, PrivateAttr, field_validator, model_validator

from omnigent.telemetry.surface import SignOffClient

TicketStageId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_-]*$")]
TicketStageColor = Literal["gray", "blue", "purple", "pink", "red", "orange", "amber", "green"]
TicketStageIcon = Literal[
    "circle-dashed",
    "circle",
    "circle-dot",
    "circle-check",
    "clipboard-list",
    "eye",
    "clock",
    "pause",
    "search",
    "flag",
    "wrench",
    "rocket",
]
TicketEventKind = Literal["created", "updated", "comment", "execution", "output"]
LEGACY_STATUS_CODES = {"open": 0, "in_progress": 1, "done": 2, "planning": 3, "review": 4}
DEFAULT_STAGE_NAMES = {
    "open": "Open",
    "in_progress": "Working",
    "review": "Review",
    "done": "Done",
}
EVENT_CODES = {"created": 0, "updated": 1, "comment": 2, "execution": 3, "output": 4}
# ``requested_by`` of a ticket another project's agent filed on this board.
INTAKE_REQUESTER_PREFIX = "project:"
NOTIFICATION_PENDING = 0
NOTIFICATION_QUEUED = 1
NOTIFICATION_SKIPPED = 2
# Pending, but batched into the orchestrator's next digest instead of waking it.
NOTIFICATION_DIGEST = 3
# A person's comment handed to the ticket's worker sessions; resolved by a worker reply.
NOTIFICATION_AWAITING_WORKER = 4
# A person's comment no worker answered in time; urgent for the orchestrator only.
NOTIFICATION_ESCALATED = 5
# Given up: not delivered within the age cap, so it's no longer retried.
NOTIFICATION_UNDELIVERABLE = 6
TICKET_PAGE_MAX = 100
# A ticket's number as people write it, e.g. "T-412". A bare "#412" would read as a GitHub
# pull request, which ticket titles often cite.
TICKET_NUMBER_PREFIX = "T-"
_TICKET_NUMBER_REF = re.compile(r"(?:t-?|#)?([1-9][0-9]{0,14})", re.IGNORECASE)


def ticket_number_ref(number: int) -> str:
    """How people write ticket *number*: ``T-412``."""
    return f"{TICKET_NUMBER_PREFIX}{number}"


def parse_ticket_number(value: str) -> int | None:
    """The number in a ticket reference such as ``T-412``, ``t412``, ``#412`` or ``412``.

    None for anything else, including a ticket's hex ID, which is never this short.
    """
    match = _TICKET_NUMBER_REF.fullmatch(value.strip())
    return int(match.group(1)) if match else None


# Event positions are 32-bit; reading backwards from this returns the latest page.
TICKET_EVENT_POSITION_MAX = 2**31 - 1
STAGE_EDIT_TICKET_MAX = 500


class TicketStageDefinition(BaseModel):
    """User-editable stage fields shared by the board and agent tools."""

    model_config = ConfigDict(extra="forbid")

    id: TicketStageId
    name: str = Field(min_length=1, max_length=60)
    instructions: str = Field(default="", max_length=500)
    color: TicketStageColor | None = Field(
        default=None, description="Visual color only; null uses the default appearance."
    )
    icon: TicketStageIcon | None = Field(
        default=None, description="Visual icon only; null uses the default appearance."
    )

    @field_validator("name", "instructions")
    @classmethod
    def trim_text(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def require_name(self) -> TicketStageDefinition:
        if not self.name:
            raise ValueError("stage name must not be empty")
        return self


TicketOutcome = Literal["done", "cancelled"]
# Project config key mapping an end stage's ID to its outcome; absent means "done".
# Outcomes live in config, not in the stage document, so older servers still read it.
TICKET_OUTCOMES_CONFIG_KEY = "ticket_outcomes"


class TicketStage(TicketStageDefinition):
    is_complete: bool = Field(
        default=False,
        description=(
            "True for an end stage: moving a ticket there finishes it. End stages come after "
            "every other stage. When no stage sets it, the last stage is the end stage."
        ),
    )
    outcome: TicketOutcome | None = Field(
        default=None,
        description=(
            "An end stage's outcome: done counts as delivered, cancelled is finished but not "
            "delivered. Omitted on an end stage means done; always null on other stages."
        ),
    )


class TicketStages(BaseModel):
    """One project-owned configuration document, not a transition engine."""

    model_config = ConfigDict(extra="forbid")

    stages: list[TicketStage] = Field(min_length=1, max_length=20)
    initial_stage_id: TicketStageId | None = Field(
        default=None, description="Derived from the first stage; supplied values are ignored."
    )

    @model_validator(mode="after")
    def validate_stages(self) -> TicketStages:
        if len({stage.id for stage in self.stages}) != len(self.stages):
            raise ValueError("stage IDs must be unique")
        if len({stage.name.casefold() for stage in self.stages}) != len(self.stages):
            raise ValueError("stage names must be unique")
        self.initial_stage_id = self.stages[0].id
        ends = [stage.is_complete for stage in self.stages]
        first_end = ends.index(True) if any(ends) else len(ends) - 1
        if any(ends) and not all(ends[first_end:]):
            if sum(ends) > 1:
                raise ValueError("end stages must come after every other stage")
            # One misplaced flag is a client that still treats completion as positional.
            first_end = len(ends) - 1
        ends = [index >= first_end for index in range(len(ends))]
        if first_end == 0 and len(self.stages) > 1:
            raise ValueError("the first stage can't be an end stage, since tickets start there")
        self.stages = [
            stage.model_copy(
                update={
                    "is_complete": end,
                    "outcome": (stage.outcome or "done") if end else None,
                }
            )
            for stage, end in zip(self.stages, ends, strict=True)
        ]
        return self

    def stored(self) -> dict[str, Any]:
        """The document saved on the project. Outcomes are kept in project config instead."""
        return self.model_dump(exclude={"stages": {"__all__": {"outcome"}}})


def _any_stage_sets(stages: Sequence[Any], field: str) -> bool:
    return any(
        field in stage if isinstance(stage, Mapping) else field in stage.model_fields_set
        for stage in stages
    )


class UpdateTicketStages(TicketStages):
    moves: dict[TicketStageId, TicketStageId] = Field(default_factory=dict, max_length=20)
    review_stage_id: TicketStageId | None = Field(
        default=None,
        description="Derived from the stages and the pin; supplied values are ignored.",
    )
    pinned_review_stage_id: TicketStageId | None = Field(
        default=None,
        description=(
            "Pin the stage that hands tickets to the project's Reviewer: an active stage other "
            "than the first, never an end stage. null unpins it, and omitting it keeps the "
            "current pin. "
            'Unpinned, it is a `code_review` stage, else one with ID `review` or "review" in '
            "its name."
        ),
    )

    _sent_end_flags: bool = PrivateAttr(default=False)
    _sent_outcomes: bool = PrivateAttr(default=False)

    @property
    def sent_end_flags(self) -> bool:
        """Whether the request set ``is_complete`` on any stage, before defaults filled it."""
        return self._sent_end_flags

    @property
    def sent_outcomes(self) -> bool:
        """Whether the request set ``outcome`` on any stage, before defaults filled it."""
        return self._sent_outcomes

    @model_validator(mode="wrap")
    @classmethod
    def note_sent_fields(cls, data: Any, handler: Any) -> UpdateTicketStages:
        update = handler(data)
        raw = data.get("stages") if isinstance(data, Mapping) else None
        if isinstance(raw, Sequence):
            update._sent_end_flags = _any_stage_sets(raw, "is_complete")
            update._sent_outcomes = _any_stage_sets(raw, "outcome")
        return update

    @model_validator(mode="after")
    def validate_moves(self) -> UpdateTicketStages:
        surviving = {stage.id for stage in self.stages}
        if any(
            source in surviving or target not in surviving for source, target in self.moves.items()
        ):
            raise ValueError("move targets must survive and move sources must be removed stages")
        between = working_stage_ids(self.stages)
        if self.pinned_review_stage_id is not None and self.pinned_review_stage_id not in between:
            raise ValueError(
                "the review stage must be an active stage other than the first, not an end stage"
            )
        return self


# Project config ``review.stage`` names the stage that hands tickets to the Reviewer.
REVIEW_CONFIG_KEY = "review"
DEFAULT_REVIEW_STAGE_ID = "code_review"
_REVIEW_NAME = re.compile(r"\breview", re.IGNORECASE)


StageLike = TicketStage | Mapping[str, Any]


def _stage_field(stage: StageLike, name: str) -> Any:
    return stage.get(name) if isinstance(stage, Mapping) else getattr(stage, name)


def stage_is_end(stages: Sequence[StageLike], index: int) -> bool:
    """Whether the stage at *index* is an end stage. Without flags, only the last one is."""
    if any(_stage_field(stage, "is_complete") for stage in stages):
        return bool(_stage_field(stages[index], "is_complete"))
    return index == len(stages) - 1


def end_stage_ids(stages: Sequence[StageLike]) -> list[str]:
    """IDs of the stages that finish a ticket, in board order."""
    return [
        str(_stage_field(stage, "id"))
        for index, stage in enumerate(stages)
        if stage_is_end(stages, index)
    ]


def active_stage_ids(stages: Sequence[StageLike]) -> list[str]:
    """IDs of the stages before the end stages, in board order, the first included."""
    return [
        str(_stage_field(stage, "id"))
        for index, stage in enumerate(stages)
        if not stage_is_end(stages, index)
    ]


def working_stage_ids(stages: Sequence[StageLike]) -> list[str]:
    """Active stages after the first: where tickets are worked on and can stall."""
    return active_stage_ids(stages)[1:]


def last_active_stage_id(stages: Sequence[StageLike]) -> str | None:
    """The stage just before the end stages, or ``None`` when every stage ends tickets."""
    active = active_stage_ids(stages)
    return active[-1] if active else None


def configured_outcomes(config: Mapping[str, Any] | None) -> dict[str, TicketOutcome]:
    """End stage ID to outcome, from project config. Only cancelled ones are recorded."""
    raw = (config or {}).get(TICKET_OUTCOMES_CONFIG_KEY)
    if not isinstance(raw, Mapping):
        return {}
    return {
        str(stage_id): outcome
        for stage_id, outcome in raw.items()
        if outcome in ("done", "cancelled")
    }


def stage_outcome(
    stages: Sequence[StageLike], stage_id: str, config: Mapping[str, Any] | None = None
) -> TicketOutcome | None:
    """The outcome of *stage_id* if it's an end stage, else ``None``.

    A stage's own ``outcome`` wins, as on documents the server returns; a stored document
    has none, so *config* supplies it. Done is the default.
    """
    if stage_id not in end_stage_ids(stages):
        return None
    for stage in stages:
        if _stage_field(stage, "id") == stage_id:
            own = _stage_field(stage, "outcome")
            if own in ("done", "cancelled"):
                return own
    return configured_outcomes(config).get(stage_id, "done")


def done_stage_ids(
    stages: Sequence[StageLike], config: Mapping[str, Any] | None = None
) -> list[str]:
    """End stages whose tickets count as delivered, judged as :func:`stage_outcome` does."""
    return [
        stage_id
        for stage_id in end_stage_ids(stages)
        if stage_outcome(stages, stage_id, config) == "done"
    ]


def with_configured_outcomes(
    document: Mapping[str, Any], config: Mapping[str, Any] | None
) -> dict[str, Any]:
    """A stored stage document with each stage's outcome filled in from project config."""
    outcomes = configured_outcomes(config)
    return {
        **document,
        "stages": [
            {**stage, "outcome": outcomes.get(str(stage.get("id")))}
            for stage in document.get("stages") or []
        ],
    }


def configured_review_stage(config: Mapping[str, Any] | None) -> str | None:
    """The stage ID the project picked as its review stage, if it picked one."""
    raw = (config or {}).get(REVIEW_CONFIG_KEY)
    stage = raw.get("stage") if isinstance(raw, Mapping) else None
    return stage if isinstance(stage, str) and stage else None


def review_stage_id(
    stages: Sequence[StageLike], config: Mapping[str, Any] | None = None
) -> str | None:
    """The stage that hands tickets to the project's Reviewer, or ``None`` without one.

    Only an active stage other than the first counts. In order: the project's pick
    (config ``review.stage``), a ``code_review`` stage, then the first stage with ID
    ``review`` or the word "review" in its name, like "Agent review".
    """
    ids = working_stage_ids(stages)
    configured = configured_review_stage(config)
    if configured in ids:
        return configured
    if DEFAULT_REVIEW_STAGE_ID in ids:
        return DEFAULT_REVIEW_STAGE_ID
    names = {str(_stage_field(stage, "id")): _stage_field(stage, "name") for stage in stages}
    for stage_id in ids:
        if stage_id == "review" or _REVIEW_NAME.search(str(names.get(stage_id) or "")):
            return stage_id
    return None


def default_ticket_stages() -> TicketStages:
    return TicketStages(
        stages=[
            TicketStage(id=stage_id, name=name) for stage_id, name in DEFAULT_STAGE_NAMES.items()
        ],
    )


class TicketLabel(BaseModel):
    model_config = ConfigDict(extra="forbid")

    key: str = Field(min_length=1, max_length=64)
    value: str | None = Field(default=None, max_length=256)

    @field_validator("key")
    @classmethod
    def trim_key(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("label key must not be empty")
        return value.strip()


#: The most label keys one listing returns; a key past this is rare enough to type as a link.
LABEL_KEYS_MAX = 200


class TicketLabelKeyCount(BaseModel):
    key: str = Field(description="A label key used on at least one of the project's tickets.")
    value_count: int = Field(
        description="How many distinct values it has on unfinished tickets, in any letter case: "
        "the lanes grouping the board by it makes."
    )


class TicketLabelKeys(BaseModel):
    """The label keys a project's tickets use, by key."""

    data: list[TicketLabelKeyCount]
    has_more: bool = Field(description="More keys exist past the page's limit.")


_ARTIFACT_PATH = re.compile(
    r"/v1/projects/([0-9a-fA-F-]{32,36})/files/([0-9a-fA-F-]{32,36})(?:/content)?"
)


def _hex(value: str) -> str:
    return value.replace("-", "").lower()


# Spaces, control characters and invisible zero-width ones, which no shareable link needs.
_UNSAFE_LINK_CHARACTERS = re.compile(r"[\s\x00-\x1f\x7f\u200b-\u200d\u2060\ufeff]")


def external_link_parts(value: str) -> SplitResult:
    """*value* split as an outside web link, refusing anything a browser shouldn't open.

    Only HTTP and HTTPS links with a host pass, so ``javascript:`` and ``data:`` never do.
    """
    url = value.strip()
    parts = urlsplit(url)
    if parts.scheme not in ("https", "http") or not parts.hostname:
        raise ValueError("links must be HTTP or HTTPS")
    if parts.username or parts.password or _UNSAFE_LINK_CHARACTERS.search(url):
        raise ValueError("links must not contain credentials, spaces or control characters")
    return parts._replace(netloc=parts.netloc.lower())


def external_link_url(value: str) -> str:
    """*value* as a checked outside web link, with its host in lower case."""
    return urlunsplit(external_link_parts(value))


class TicketOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    type: Literal["pull_request", "link", "artifact"]
    url: str = Field(min_length=1, max_length=2048)

    @model_validator(mode="after")
    def canonicalize(self) -> TicketOutput:
        if self.type == "artifact":
            # Project artifacts live on this server, so they are stored as its
            # relative content path rather than an external link.
            match = _ARTIFACT_PATH.fullmatch(self.url.strip())
            if match is None:
                raise ValueError(
                    "artifact outputs must be a project file path from sys_project_artifact_save "
                    "or sys_project_link_save"
                )
            self.url = f"/v1/projects/{_hex(match[1])}/files/{_hex(match[2])}/content"
            return self
        parts = external_link_parts(self.url)
        if self.type == "pull_request":
            match = re.match(
                r"(.+/(?:pull|pull-requests|merge_requests)/[1-9][0-9]*)(?:/.*)?$", parts.path
            )
            if match is None:
                raise ValueError("provide a pull request URL")
            parts = parts._replace(path=match[1], query="", fragment="")
        self.url = urlunsplit(parts)
        return self


OWNER_DESCRIPTION = (
    "The person the ticket belongs to: the sign-in ID of the project's owner or a shared "
    "member. It defaults to the requester. Ownership grants no powers: approvals and "
    "questions for people still follow the requester."
)


class CreateTicket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=3000)
    labels: list[TicketLabel] = Field(default_factory=list, max_length=20)
    requested_by: str | None = Field(
        default=None,
        min_length=1,
        max_length=320,
        description=(
            "Who asked for this work, when it isn't the person you act for: e.g. the requester "
            "of the ticket you're splitting or following up. Only the project owner's agents may "
            "set it, and it must name a project member. Omit to credit the person you act for."
        ),
    )
    owner_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=256,
        description=OWNER_DESCRIPTION,
    )

    @field_validator("title")
    @classmethod
    def trim_title(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("title must not be empty")
        return value.strip()

    @field_validator("requested_by", "owner_id")
    @classmethod
    def trim_requester(cls, value: str | None) -> str | None:
        return value.strip() or None if value is not None else None

    @field_validator("labels")
    @classmethod
    def unique_keys(cls, labels: list[TicketLabel]) -> list[TicketLabel]:
        if len({label.key for label in labels}) != len(labels):
            raise ValueError("label keys must be unique")
        return labels


class SetTicketOwner(BaseModel):
    """Hand a ticket to another person."""

    model_config = ConfigDict(extra="forbid")

    owner_id: str = Field(
        min_length=1,
        max_length=256,
        description="The new owner's sign-in ID: the project's owner or a shared member.",
    )


# Room left in a ticket description for the "From the <project>" note on intake tickets.
INTAKE_DESCRIPTION_MAX_LENGTH = 2600


class FileIntakeTicket(BaseModel):
    """An agent in one project files a ticket on another project's board."""

    model_config = ConfigDict(extra="forbid")

    title: str = Field(min_length=1, max_length=160)
    description: str = Field(default="", max_length=INTAKE_DESCRIPTION_MAX_LENGTH)

    @field_validator("title")
    @classmethod
    def trim_title(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("title must not be empty")
        return value.strip()


TicketCommentAudience = Literal["human", "agents"]
AUDIENCE_DESCRIPTION = (
    "Who the comment is for. Omit for the default: comments from people and the project "
    "orchestrator are for the human, worker comments are agent notes that the board folds "
    "away. A worker sets human only for a question or request the human must answer."
)
FINAL_DESCRIPTION = (
    "Mark this comment as the ticket's final update: the plain-language result the board pins "
    "under the description while the ticket stays in its completed stage. Only valid when the "
    "ticket is, or this edit moves it, in the completed stage; always for the human."
)


def _require_human_final(final: bool, audience: str | None) -> None:
    if final and audience == "agents":
        raise ValueError("a final update is for the human; omit audience or set it to human")


class UpdateTicket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    title: str | None = Field(default=None, min_length=1, max_length=160)
    description: str | None = Field(default=None, max_length=3000)
    stage_id: TicketStageId | None = Field(
        default=None,
        description="A stage ID from this project's ticket list or stage definitions.",
    )
    labels: list[TicketLabel] | None = Field(default=None, max_length=20)
    add_labels: list[TicketLabel] | None = Field(
        default=None,
        max_length=20,
        description=(
            "Labels to add, replacing any with the same key, applied to the ticket's current "
            "labels in one write so concurrent label edits survive. Not with labels."
        ),
    )
    remove_labels: list[str] | None = Field(
        default=None,
        max_length=20,
        description="Label keys to remove, applied in the same write. Not with labels.",
    )
    owner_id: str | None = Field(
        default=None,
        min_length=1,
        max_length=256,
        description=(
            "Hand the ticket to this person: the sign-in ID of the project's owner or a shared "
            "member. Naming the current owner changes nothing. Ownership grants no powers: "
            "approvals and questions for people still follow the requester."
        ),
    )
    comment: str | None = Field(default=None, min_length=1, max_length=2000)
    audience: TicketCommentAudience | None = Field(default=None, description=AUDIENCE_DESCRIPTION)
    final: bool = Field(default=False, description=FINAL_DESCRIPTION)

    @field_validator("owner_id")
    @classmethod
    def trim_owner(cls, value: str | None) -> str | None:
        return value.strip() or None if value is not None else None

    @model_validator(mode="after")
    def final_needs_comment(self) -> UpdateTicket:
        if self.final and self.comment is None:
            raise ValueError("final requires a comment")
        _require_human_final(self.final, self.audience)
        return self

    @model_validator(mode="after")
    def labels_or_label_changes(self) -> UpdateTicket:
        if self.labels is not None and self.has_label_changes:
            raise ValueError("send labels, or add_labels/remove_labels, not both")
        added = {label.key for label in self.add_labels or []}
        if len(added) != len(self.add_labels or []):
            raise ValueError("add_labels keys must be unique")
        if added & set(self.remove_labels or []):
            raise ValueError("a label key can't be both added and removed")
        return self

    @property
    def has_label_changes(self) -> bool:
        return self.add_labels is not None or self.remove_labels is not None

    def labels_after(self, current: list[dict[str, Any]] | None) -> list[dict[str, Any]] | None:
        """The full label list this edit leaves on a ticket whose labels are *current*.

        ``None`` when it doesn't touch labels. ``add_labels`` replace a same-key label in
        place and otherwise append; ``remove_labels`` drop keys.

        :raises ValueError: when the result has more than 20 labels.
        """
        if self.labels is not None:
            return [label.model_dump(exclude_none=True) for label in self.labels]
        if not self.has_label_changes:
            return None
        added = {label.key: label.model_dump(exclude_none=True) for label in self.add_labels or []}
        removed = set(self.remove_labels or [])
        result: list[dict[str, Any]] = []
        for label in current or []:
            key = label.get("key") if isinstance(label, dict) else None
            if key in removed:
                continue
            result.append(added.pop(key) if key in added else label)
        result.extend(added.values())
        if len(result) > 20:
            raise ValueError("a ticket can have at most 20 labels")
        return result

    @field_validator("title", "comment")
    @classmethod
    def trim_nonempty(cls, value: str | None) -> str | None:
        if value is not None and not value.strip():
            raise ValueError("text must not be empty")
        return value.strip() if value is not None else None

    @field_validator("labels")
    @classmethod
    def unique_keys(cls, labels: list[TicketLabel] | None) -> list[TicketLabel] | None:
        return None if labels is None else CreateTicket.unique_keys(labels)


class MarkTicketSeen(BaseModel):
    """The latest activity position the viewer has seen; later positions read as new."""

    model_config = ConfigDict(extra="forbid")

    seen_position: int = Field(ge=-1, le=2**31 - 1)


class CommentOnTicket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=2000)
    kind: Literal["comment", "execution"] = "comment"
    outputs: list[TicketOutput] = Field(default_factory=list, max_length=10)
    audience: TicketCommentAudience | None = Field(default=None, description=AUDIENCE_DESCRIPTION)
    final: bool = Field(default=False, description=FINAL_DESCRIPTION)

    @model_validator(mode="after")
    def final_is_for_human(self) -> CommentOnTicket:
        _require_human_final(self.final, self.audience)
        return self

    @field_validator("text")
    @classmethod
    def trim_text(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("comment must not be empty")
        return value.strip()


class AddTicketOutputs(BaseModel):
    """Attachments to add to a ticket without a comment, such as a link a person pinned."""

    model_config = ConfigDict(extra="forbid")

    outputs: list[TicketOutput] = Field(min_length=1, max_length=10)


class TicketSessionLinkOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["attach", "remove"] = "attach"
    involvement: str | None = Field(
        default=None,
        max_length=300,
        description="Brief contribution to this ticket. Omit to retain it; empty clears it.",
    )

    @field_validator("involvement")
    @classmethod
    def trim_involvement(cls, value: str | None) -> str | None:
        return value.strip() if value is not None else None

    @model_validator(mode="after")
    def involvement_only_on_attach(self) -> TicketSessionLinkOptions:
        if self.action == "remove" and self.involvement is not None:
            raise ValueError("involvement is only valid when attaching or updating a link")
        return self


class LinkTicketSession(TicketSessionLinkOptions):
    session_id: str


class LinkRelatedTicket(BaseModel):
    model_config = ConfigDict(extra="forbid")

    related_ticket_id: str
    action: Literal["attach", "remove"] = "attach"


@dataclass(frozen=True)
class TicketActor:
    user_id: str | None
    session_id: str | None = None
    agent_id: str | None = None
    # A person's request: the app it came from, recorded on the sign-offs it gives.
    client: SignOffClient | None = None


class ImportPullRequest(BaseModel):
    """Body for importing an outside GitHub pull request as a ticket."""

    model_config = ConfigDict(extra="forbid")

    url: str = Field(
        min_length=1,
        max_length=2048,
        description="The PR's URL, e.g. https://github.com/<owner>/<repo>/pull/<n>.",
    )
    record: dict[str, Any] | None = Field(
        default=None,
        description="A recorded GitHub pull-request object to use instead of reading GitHub, "
        "for offline intake and dry runs. It must match the URL.",
    )


class RevertDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    shas: list[str] | None = Field(
        default=None,
        max_length=50,
        description="Full SHAs of the landed commits to revert. Omit to revert the "
        "ticket's commits in the unpushed range, as the push prefix maps them.",
    )


class LandTicketRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sha: str = Field(
        min_length=40,
        max_length=40,
        description="The full 40-character commit SHA the Reviewer approved.",
    )
    dry_run: bool = Field(
        default=False,
        description="Only check every landing gate (approval, risk-ok, owner-ok, kind and "
        "product-ok, fast-forward) and report, without queueing. Works when the queue is "
        "off; run it before landing by hand.",
    )

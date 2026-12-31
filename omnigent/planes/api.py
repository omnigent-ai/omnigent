"""Requests and replies shared by the plane interfaces."""

import math
from datetime import date
from typing import Annotated, Any, Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator

from omnigent.stores.conversation_store import DeliveryClaim

PROMPT_ANSWER_CONTENT_LIMIT = 32 * 1024
PROMPT_ANSWER_LIST_LIMIT = 1024


def bounded_prompt_answer_content(value: Any) -> Any:
    """Bound work and escaped JSON size before validators or serializers traverse values."""
    if value is None:
        return value
    if not isinstance(value, dict) or len(value) > 64:
        raise ValueError("Question answer must have at most 64 fields")
    remaining = PROMPT_ANSWER_CONTENT_LIMIT - 2
    members = 0

    def charge(size: int) -> None:
        nonlocal remaining
        remaining -= size
        if remaining < 0:
            raise ValueError("Question answer is too large")

    def text(item: str) -> None:
        if len(item) > remaining:
            raise ValueError("Question answer is too large")
        charge(2)
        for char in item:
            point = ord(char)
            charge(
                2
                if char in '"\\\b\f\n\r\t'
                else 12
                if point > 0xFFFF
                else 6
                if point < 32 or point > 126
                else 1
            )

    for index, (key, item) in enumerate(value.items()):
        if not isinstance(key, str):
            raise ValueError("Question answer field names must be strings")
        charge((2 if index else 0) + 2)
        text(key)
        if isinstance(item, str):
            text(item)
        elif isinstance(item, list):
            members += len(item)
            if members > PROMPT_ANSWER_LIST_LIMIT:
                raise ValueError("Question answer has too many list entries")
            charge(2 + max(0, len(item) - 1) * 2)
            for member in item:
                if not isinstance(member, str):
                    raise ValueError("Question answer lists must contain strings")
                text(member)
        elif item is None or isinstance(item, bool):
            charge(5 if item is False else 4)
        elif isinstance(item, int):
            if item.bit_length() > 1024:
                raise ValueError("Question answer number is too large")
            charge(len(str(item)))
        elif isinstance(item, float) and math.isfinite(item):
            charge(len(str(item)))
        else:
            raise ValueError("Question answer contains an unsupported value")
    return value


PLANE_API_VERSION = "1.2"
PLANE_API_HEADER = "X-Omnigent-Plane-Api"
PLANE_TOKEN_HEADER = "X-Omnigent-Plane-Token"
ROLE_SESSION_PATH = "/internal/v1/role-sessions"
DELEGATED_ROLE_SESSION_PATH = ROLE_SESSION_PATH + "/delegated"
ROLE_DELEGATION_HEADER = "X-Omnigent-Role-Delegation"
TICKET_WRITE_PATH = "/internal/v1/ticket-writes"
# Older receivers ignore unknown request fields, so they would drop priority and still
# report success. A write that sets priority goes to these operations instead, which
# older receivers answer with an unmarked 404 before writing, so the sender falls back.
# No proxy may retry ticket writes: a retry that reached an older receiver after the first
# attempt ran would get that 404, and the fallback would apply the write a second time.
PRIORITY_CREATE_OPERATION = "create-with-priority"
PRIORITY_UPDATE_OPERATION = "update-with-priority"
GUARDED_UPDATE_OPERATION = "update-guarded"
GUARDED_COMMENT_OPERATION = "comment-guarded"
TICKET_WRITE_HEADER = "X-Omnigent-Ticket-Write"
SESSION_PROMPT_ANSWER_PATH = "/internal/v1/session-prompts/answer"


class SessionPromptAnswer(BaseModel):
    """A bounded Factory answer, with no permission-persistence controls."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    session_id: str = Field(min_length=1, max_length=64)
    elicitation_id: str = Field(min_length=1, max_length=256, pattern=r"^[a-zA-Z0-9_.:-]+$")
    generation: str = Field(min_length=1, max_length=128)
    action: Literal["accept", "decline", "cancel"]
    content: dict[str, str | int | float | bool | list[str] | None] | None = Field(
        default=None, max_length=64
    )

    @field_validator("content", mode="before")
    @classmethod
    def bounded_content(cls, value: Any) -> Any:
        return bounded_prompt_answer_content(value)


class SessionPromptAnswerRequest(BaseModel):
    """Verified source authority rechecked by the server holding the target waiter."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    workspace_id: int
    project_id: str
    source_session_id: str
    source_runner_id: str
    principal_id: str | None
    user_id: str | None
    level_cap: int | None
    host_id: str | None
    answer: SessionPromptAnswer
    deadline_epoch: float | None = Field(default=None, allow_inf_nan=False)


class SessionPromptAnswerReply(BaseModel):
    """Only a positive waiter acknowledgement reports acceptance."""

    model_config = ConfigDict(extra="forbid", frozen=True)
    outcome: Literal[
        "accepted",
        "stale",
        "expired",
        "unsupported",
        "not_delivered",
        "delivery_unknown",
    ]


class PlaneError(BaseModel):
    """A stable error body without session data or credentials."""

    code: str
    message: str
    retry_after: int | None = None
    delivery_refused: bool = Field(default=False, exclude_if=lambda value: value is False)


class TurnDeliveryRequest(BaseModel):
    """A turn authored by a project's user, for the session plane to accept."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    workspace_id: int
    project_id: str
    stable_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    text: str
    user_id: str | None
    automatic: str | None = None
    label_keys: tuple[str, ...] | None = None
    delivery_claim: DeliveryClaim | None = None
    #: A connection's saved ``ConnectionDelivery``, whose notice dispatch adds to the turn.
    connection_delivery: dict[str, str] | None = None
    #: The most the turn may do in the project, kept as a forwarded input's cap until it ends.
    level_cap: int | None = None


class TurnDeliveryReply(BaseModel):
    """The successful reply shared with the later transport implementation."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    result: Literal["delivering", "saved"]


class SessionInterruptRequest(BaseModel):
    """Request the ordinary Stop for a session in this project."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    workspace_id: int
    project_id: str
    session_id: str


class SessionInterruptReply(BaseModel):
    """Whether Stop reached the runner or the plane predates this operation."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    result: Literal["stopped", "unsupported"]


class WithdrawForwardsRequest(BaseModel):
    """Drop a session's queued forwards that came through one removed Slack link."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    workspace_id: int
    project_id: str
    session_id: str
    binding_id: str = Field(pattern=r"^[0-9a-f]{32}$")


class WithdrawForwardsReply(BaseModel):
    """How many queued forwards the session plane dropped."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    dropped: int = Field(ge=0)


class TurnDelivery(Protocol):
    """Accept a turn without exposing session storage to its caller."""

    async def deliver(self, session_id: str, request: TurnDeliveryRequest) -> bool | None:
        """Return True for saved, False to drop, or None to retry.

        A delivery must refuse a closed or archived session and save no input to it.
        Receipt capacity raises FactoryDeliveryDeferred with the admission wait.
        """
        ...

    async def withdraw_forwards(
        self, session_id: str, workspace_id: int, project_id: str, binding_id: str
    ) -> int:
        """Drop the session's unclaimed forwards through a removed link; how many.

        A session plane that predates this request drops nothing, which is logged.
        """
        ...


def delivery_keeps_level_cap(delivery: object) -> bool:
    """Whether *delivery* keeps a turn's level cap until the turn ends.

    A delivery says so with a ``keeps_level_cap = True`` class attribute, which a delivery
    that wraps another can declare or forward. Any other delivery would run the turn uncapped.
    """
    return getattr(delivery, "keeps_level_cap", False) is True


class CrossReplicaInterrupt(Protocol):
    """A delivery that can reach the replica holding the session's runner implements this.

    A delivery advertising this capability must authenticate the router,
    because the receiver acts as the session owner.
    """

    interrupt_reaches_other_replicas: bool

    async def interrupt(self, request: SessionInterruptRequest) -> SessionInterruptReply:
        """Return stopped when Stop reached the runner, or unsupported for an older plane.

        Refused or unreachable local Stops raise; receivers never forward another hop.
        """
        ...


class CrossReplicaPromptAnswers(Protocol):
    """An authenticated delivery to the replica owning the prompt; never a local fallback."""

    prompt_answers_reach_other_replicas: bool

    async def answer_prompt(
        self, request: SessionPromptAnswerRequest
    ) -> SessionPromptAnswerReply: ...


class TurnEndedEvent(BaseModel):
    """A completed turn, retaining its observed transcript boundary."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    kind: Literal["turn_ended"] = "turn_ended"
    session_id: str
    owner_id: str | None
    owner_generation: str | None = None
    status: str
    at: int
    boundary: int | None = None
    session_created_at: int | None = None


class CostEvent(BaseModel):
    """An approximate cost increment, dated and rounded by the session plane."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    kind: Literal["cost"] = "cost"
    session_id: str
    root_session_id: str
    owner_id: str | None
    owner_generation: str | None = None
    day: date
    micro_usd: int


SessionEvent = TurnEndedEvent | CostEvent


class SessionEventsRequest(BaseModel):
    """One bounded batch for a project in one workspace."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    workspace_id: int
    events: list[SessionEvent] = Field(max_length=50)


class SessionEvents(Protocol):
    """Deliver disposable hints; saved project state supplies eventual recovery."""

    def ready(self) -> bool:
        """Whether this receiver has advertised support for session events."""
        ...

    async def probe(self, project_id: str) -> None:
        """Refresh receiver capabilities without applying events."""
        ...

    async def send(self, project_id: str, request: SessionEventsRequest) -> None:
        """Accept a batch, or raise if the batch was lost."""
        ...


class SessionEventsUnsupported(RuntimeError):
    """The receiver definitively cannot apply this batch; local dispatch is safe."""


MAX_TICKET_ACTIVITY_IDS = 100


class TicketActivityRequest(BaseModel):
    """One post-commit ticket activity hint for a project; ``None`` names every ticket."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    workspace_id: int
    ticket_ids: list[Annotated[str, Field(min_length=1, max_length=64)]] | None = Field(
        default=None, max_length=MAX_TICKET_ACTIVITY_IDS
    )


class TicketActivityPeer(Protocol):
    """Deliver a hint to the server holding a project's open board sockets."""

    def send(self, project_id: str, request: TicketActivityRequest) -> None:
        """Accept the hint, or raise if it was lost."""
        ...


class TicketActivityUnsupported(RuntimeError):
    """The peer has no ticket activity route; stop sending to it for a while."""


class TicketActivityProjectUnavailable(RuntimeError):
    """The peer does not serve this project now; drop its hints, other projects still send."""


class RoleSessionAuthority(BaseModel):
    """The account generation captured when the caller authenticated."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    user_id: str
    generation: str | None

    @classmethod
    def capture(cls) -> "RoleSessionAuthority | None":
        from omnigent.db.account_authority import account_generation, current_account_user

        user_id = current_account_user()
        return cls(user_id=user_id, generation=account_generation(user_id)) if user_id else None


class RoleSessionRequest(BaseModel):
    """A role start whose settings and retry key the project plane selected."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    workspace_id: int
    project_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    identity_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    start_key: str = Field(min_length=1, max_length=512)
    user_id: str | None
    title: str
    fields: dict[str, Any] = Field(default_factory=dict)
    identity_source: str | None = None
    stopped_session_id: str | None = None
    authority: RoleSessionAuthority | None = None
    client_surface: str | None = Field(
        default=None, pattern=r"^(web|desktop|ios|android|mobile|cli|unknown)$"
    )
    browser_agent_tools: str | None = Field(default=None, pattern=r"^(on|trusted)$")
    caller_slice_keyed: bool = False
    started_by: str | None = None
    starter_authority: RoleSessionAuthority | None = None


class RoleSessionReply(BaseModel):
    """The ready session created or found by a role-start request."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    session_id: str
    joined: bool


class RoleSessions(Protocol):
    """Create a session without exposing session writes to the project plane."""

    async def create(self, request: RoleSessionRequest) -> RoleSessionReply: ...

    async def discard(self, session_id: str) -> None:
        """Archive a losing role session without removing its work, when supported."""
        ...


class TicketWriteActor(BaseModel):
    """Audit claims only; the receiver reloads session authority and identity."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    session_id: str
    user_id: str | None
    agent_identity_id: str | None


class TicketWriteRequest(BaseModel):
    """The destination and source session shared by every ticket write."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    workspace_id: int
    project_id: str
    actor: TicketWriteActor
    opener_item_id: str | None = None


class TicketCreateRequest(TicketWriteRequest):
    """File a ticket on the destination board."""

    title: str
    description: str = ""
    stage_id: str | None = None
    priority: int = Field(default=0, ge=0, le=4)
    labels: list[dict[str, JsonValue]] = Field(default_factory=list)
    related_ids: list[str] = Field(default_factory=list)
    source_ticket_id: Annotated[str | None, Field(min_length=1, max_length=64)] = None
    follow_up_for: Literal["source_owner", "caller"] | None = None
    external_ref: str | None = None


class TicketUpdateRequest(TicketWriteRequest):
    """Edit a ticket; null related_ids keeps links, while an empty list clears them."""

    expected_last_position: int | None = Field(default=None, strict=True, ge=0, le=2**31 - 1)
    ticket_id: str
    title: str | None = None
    description: str | None = None
    stage_id: str | None = None
    priority: int | None = Field(default=None, ge=0, le=4)
    add_labels: list[dict[str, JsonValue]] = Field(default_factory=list)
    remove_labels: list[str] = Field(default_factory=list)
    related_ids: list[str] | None = None
    comment: str | None = None
    ask_options: list[str] | None = None
    audience: str | None = None
    final: bool = False
    verification_evidence: str | None = None
    allow_open_asks: bool = False
    outputs: list[dict[str, JsonValue]] = Field(default_factory=list)


class TicketCommentRequest(TicketWriteRequest):
    """Post a comment and its reported outputs."""

    expected_last_position: int | None = Field(default=None, strict=True, ge=0, le=2**31 - 1)
    ticket_id: str
    text: str
    audience: str | None = None
    final: bool = False
    outputs: list[dict[str, JsonValue]] = Field(default_factory=list)


class TicketIntakeRequest(TicketWriteRequest):
    """File an attributed request from the source board to the destination."""

    source_project_id: str
    ingress: Literal["mcp", "route"] = "route"
    title: str
    description: str = ""


class TicketReceipt(BaseModel):
    """The compact ticket keys returned by the current tools."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    id: str
    number: int | None
    title: str
    stage_id: str
    labels: list[dict[str, JsonValue]]
    last_position: int


class TicketAskReceipt(BaseModel):
    """An open ask's reason and the people it routes to."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    reason: str
    responders: list[str]


class TicketUpdateReceipt(TicketReceipt):
    """A ticket receipt for an update, with the open ask or null."""

    ask: TicketAskReceipt | None = None


class CommentEventReceipt(BaseModel):
    """The identity and position of the newly published comment."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    id: str
    position: int
    kind: Literal["comment"]


class CommentReceipt(BaseModel):
    """A ticket receipt paired with its new comment."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    ticket: TicketReceipt
    comment: CommentEventReceipt


class IntakeReceipt(BaseModel):
    """The same attributed intake identity the existing filing action returns."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    object: Literal["project.intake_ticket"]
    project_id: str
    id: str


type TicketWriteErrorCode = Literal[
    "resource_not_found",
    "refused",
    "invalid",
    "conflict",
    "outcome_unknown",
    "rate_limited",
    "storage_unavailable",
]


class TicketWriteError(BaseModel):
    """A definite refusal or an ambiguous outcome that must never be retried."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    code: TicketWriteErrorCode
    message: str
    retry_after: int | None = None

    @property
    def status_code(self) -> int:
        return {
            "resource_not_found": 404,
            "refused": 403,
            "invalid": 422,
            "conflict": 409,
            "outcome_unknown": 504,
            "rate_limited": 429,
            "storage_unavailable": 503,
        }[self.code]


class TicketWrites(Protocol):
    """Dispatch each write once; unknown outcomes permit no retry or local fallback.

    A writer may set ``supports_expected_last_position = True`` only if guarded
    updates and comments enforce the position atomically, including across any
    transport or wrapped writer. Absence of this capability means unsupported.
    """

    async def create(self, request: TicketCreateRequest) -> TicketReceipt | TicketWriteError: ...

    async def update(
        self, request: TicketUpdateRequest
    ) -> TicketUpdateReceipt | TicketWriteError: ...

    async def comment(
        self, request: TicketCommentRequest
    ) -> CommentReceipt | TicketWriteError: ...

    async def intake(self, request: TicketIntakeRequest) -> IntakeReceipt | TicketWriteError: ...

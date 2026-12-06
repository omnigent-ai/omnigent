"""Requests and replies shared by the plane interfaces."""

from datetime import date
from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

PLANE_API_VERSION = "1.1"
PLANE_API_HEADER = "X-Omnigent-Plane-Api"
PLANE_TOKEN_HEADER = "X-Omnigent-Plane-Token"


class PlaneError(BaseModel):
    """A stable error body without session data or credentials."""

    code: str
    message: str
    retry_after: int | None = None


class TurnDeliveryRequest(BaseModel):
    """A turn authored by a project's user, for the session plane to accept."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    workspace_id: int
    project_id: str
    stable_id: str = Field(pattern=r"^[0-9a-f]{32}$")
    text: str
    user_id: str | None
    automatic: str | None = None


class TurnDeliveryReply(BaseModel):
    """The successful reply shared with the later transport implementation."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    result: Literal["delivering", "saved"]


class TurnDelivery(Protocol):
    """Accept a turn without exposing session storage to its caller."""

    async def deliver(self, session_id: str, request: TurnDeliveryRequest) -> bool | None:
        """Return True for delivered or saved, False to drop, or None to retry later."""
        ...


class TurnEndedEvent(BaseModel):
    """A completed turn, retaining its observed transcript boundary."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    kind: Literal["turn_ended"] = "turn_ended"
    session_id: str
    owner_id: str | None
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
    day: date
    micro_usd: int


class LifecycleEvent(BaseModel):
    """A hint that a project's session display may have changed."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    kind: Literal["lifecycle"] = "lifecycle"
    session_id: str
    change: Literal[
        "archived",
        "unarchived",
        "deleted",
        "closed",
        "project_changed",
        "runner_bound",
        "runner_unbound",
    ]


SessionEvent = TurnEndedEvent | CostEvent | LifecycleEvent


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

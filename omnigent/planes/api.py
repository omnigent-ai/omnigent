"""Requests and replies shared by the plane interfaces."""

from typing import Literal, Protocol

from pydantic import BaseModel, ConfigDict, Field

PLANE_API_VERSION = "1.0"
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


class UserProjectsChangedRequest(BaseModel):
    """The workspace whose user stream should receive a project-list refresh."""

    model_config = ConfigDict(extra="ignore", frozen=True)

    workspace_id: int


class UserProjectEvents(Protocol):
    """Send best-effort refreshes without exposing session streams to callers."""

    async def projects_changed(
        self, user_id: str | None, request: UserProjectsChangedRequest
    ) -> None:
        """Notify the user's connected browsers that their project list changed."""
        ...

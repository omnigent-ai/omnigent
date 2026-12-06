"""Requests and replies shared by the plane interfaces."""

from typing import Any, Literal, Protocol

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
    authority: RoleSessionAuthority | None = None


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

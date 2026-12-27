"""Provider-owned sandbox profile contracts."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_serializer

from omnigent.onboarding.sandboxes.types import SandboxError

PROFILE_ID_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,63}$"


class ProviderSandboxProfile(BaseModel):
    """Public metadata for an authorized provider profile at an exact revision.

    Configuration and access rules stay with the provider. Revisions are opaque
    identifiers; providers must change them whenever effective settings change.
    """

    model_config = ConfigDict(
        extra="forbid", strict=True, frozen=True, revalidate_instances="always"
    )

    id: str = Field(pattern=PROFILE_ID_PATTERN)
    name: str = Field(min_length=1, max_length=100)
    description: str = Field(default="", max_length=500)
    revision: str = Field(min_length=1, max_length=64)
    # Harness ids the image ships; None = undeclared (no gating). Checked only at session
    # create; select_profile always receives None, so match on id and revision.
    # Each id is bounded too: the count alone would still let one provider send huge strings.
    harnesses: tuple[Annotated[str, Field(min_length=1, max_length=100)], ...] | None = Field(
        default=None, max_length=64
    )

    @field_validator("harnesses", mode="before")
    @classmethod
    def _harnesses_from_list(cls, value: object) -> object:
        # Strict mode rejects list -> tuple, and catalogs and JSON round trips use lists.
        return tuple(value) if isinstance(value, list) else value

    @model_serializer(mode="wrap")
    def _omit_undeclared_harnesses(self, handler):  # type: ignore[no-untyped-def]
        # Every dump path omits an undeclared list, so saved and public references stay unchanged.
        data = handler(self)
        if isinstance(data, dict) and data.get("harnesses") is None:
            data.pop("harnesses", None)
        return data


class SandboxProfileSummary(ProviderSandboxProfile):
    """Public session/host reference; execution identity stays on the server."""

    provider: str = Field(min_length=1, max_length=32)


@dataclass(frozen=True)
class SandboxProfileContext:
    """Trusted server identity for profile discovery and selection, never client input."""

    user_id: str
    workspace_id: int
    sandbox_id: str | None = None


class SandboxProfileAccessDenied(SandboxError):
    """The caller cannot currently use the requested provider profile."""


class SandboxProfileChanged(SandboxError):
    """The requested provider profile revision is no longer available."""

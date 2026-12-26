"""Role identity checks shared across the planes."""

from omnigent.factory.identity_store import LEAD_IDENTITY_UUID


def is_lead_identity(identity_id: str | None) -> bool:
    """Whether the identity is the project's reserved Lead."""
    return identity_id == LEAD_IDENTITY_UUID

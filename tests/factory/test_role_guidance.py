"""The Lead skill, the router's guidance and the ticket-work text: what they say, and which
sessions get them."""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identity_store import LEAD_IDENTITY_UUID
from omnigent.factory.instructions import (
    FactoryInstructionsProvider,
    identity_block,
    mandate_block,
)
from omnigent.factory.role_guidance import (
    COORDINATION_SECTION,
    LEAD_SKILL,
    ROUTER_GUIDANCE,
    ROUTING_SECTION,
    TICKET_WORK_INSTRUCTIONS,
)
from omnigent.factory.runtime import FactoryRuntime
from omnigent.stores.conversation_store import PROJECT_IDENTITY_LABEL_KEY
from omnigent.stores.project_store.access import DefaultProjectAccessProvider
from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore

#: The parts a session's guidance is built from.
PARTS = {
    "routing": ROUTING_SECTION,
    "coordination": COORDINATION_SECTION,
    "ticket work": TICKET_WORK_INSTRUCTIONS,
}


def _parts(text: str) -> list[str]:
    return [name for name, part in PARTS.items() if part in text]


def _project(db_uri: str, runtime: FactoryRuntime, *, opted_in: bool = True) -> str:
    """A single-user project; opting in creates its Lead and mandate."""
    project_id = uuid.uuid4().hex
    SqlAlchemyProjectStore(db_uri).create(project_id, f"Board {project_id[:6]}", None)
    if opted_in:
        runtime.settings.update(
            project_id, actor_user_id=None, changes={"enabled": True, "mandate": "Ship weekly."}
        )
    return project_id


def _session(project_id: str, identity_id: str | None = None) -> Conversation:
    session_id = uuid.uuid4().hex
    return Conversation(
        id=session_id,
        created_at=1,
        updated_at=1,
        root_conversation_id=session_id,
        project_id=project_id,
        labels={PROJECT_IDENTITY_LABEL_KEY: identity_id} if identity_id else {},
    )


@pytest.fixture
def flag() -> dict[str, bool]:
    return {"on": True}


@pytest.fixture
def runtime(db_uri: str, flag: dict[str, bool]) -> Iterator[FactoryRuntime]:
    factory = FactoryRuntime(
        db_uri,
        enabled_for=lambda _owner: flag["on"],
        access_provider=DefaultProjectAccessProvider(),
    )
    yield factory
    factory.close()


def test_each_session_gets_the_guidance_for_its_role(db_uri: str, runtime: FactoryRuntime) -> None:
    project_id = _project(db_uri, runtime)
    identities = runtime.identities
    identities.update_identity(
        project_id, LEAD_IDENTITY_UUID, actor_user_id=None, instructions="Run the board."
    )
    triage = identities.create_identity(
        project_id, actor_user_id=None, name="Triage", instructions="Sort the intake."
    )
    reviewer = identities.create_identity(
        project_id, actor_user_id=None, name="Reviewer", instructions="Review every PR."
    )
    runtime.settings.update(project_id, actor_user_id=None, changes={"router_identity": triage.id})
    provider = FactoryInstructionsProvider(runtime)
    mandate = mandate_block("Ship weekly.")

    def text(identity_id: str | None) -> str:
        found = provider.current_instructions(_session(project_id, identity_id))
        assert found is not None
        return found

    # The guidance comes last, after the session's own identity block. Anything the
    # provider puts before the mandate is its own business, so only the end is compared.
    lead = identity_block("Lead", "Run the board.")
    found = text(LEAD_IDENTITY_UUID)
    assert found.endswith(f"{mandate}\n\n{lead}\n\n{LEAD_SKILL}")
    assert _parts(found) == ["routing", "coordination"]
    # The router the owner chose, when it isn't the Lead, routes but doesn't coordinate.
    router = identity_block("Triage", "Sort the intake.")
    found = text(triage.id)
    assert found.endswith(f"{mandate}\n\n{router}\n\n{ROUTER_GUIDANCE}")
    assert _parts(found) == ["routing", "ticket work"]
    role = identity_block("Reviewer", "Review every PR.")
    found = text(reviewer.id)
    assert found.endswith(f"{mandate}\n\n{role}\n\n{TICKET_WORK_INSTRUCTIONS}")
    assert _parts(found) == ["ticket work"]
    # A plain project session, or one naming an unknown role, has Factory's tools too, so
    # it gets the ticket-work text, with no identity block.
    for plain in (None, uuid.uuid4().hex, "not-an-id"):
        found = text(plain)
        assert found.endswith(f"{mandate}\n\n{TICKET_WORK_INSTRUCTIONS}")
        assert _parts(found) == ["ticket work"] and "## Project identity" not in found
    # With no mandate, every session still gets its guidance.
    runtime.settings.update(project_id, actor_user_id=None, changes={"mandate": None})
    for identity_id, guidance in (
        (LEAD_IDENTITY_UUID, LEAD_SKILL),
        (None, TICKET_WORK_INSTRUCTIONS),
    ):
        found = text(identity_id)
        assert found.endswith(guidance) and "## Project mandate" not in found
    # Once the router setting names the Lead again, the old router is an ordinary role.
    runtime.settings.update(
        project_id, actor_user_id=None, changes={"router_identity": LEAD_IDENTITY_UUID}
    )
    assert _parts(text(triage.id)) == ["ticket work"]
    with pytest.raises(OmnigentError) as refused:
        identities.delete_identity(project_id, LEAD_IDENTITY_UUID, actor_user_id=None)
    assert refused.value.code == ErrorCode.CONFLICT
    assert _parts(text(LEAD_IDENTITY_UUID)) == ["routing", "coordination"]
    for identity in (triage, reviewer):
        assert _parts(text(identity.id)) == ["ticket work"]


@pytest.mark.parametrize("gate", ["flag-off", "not-opted-in"])
def test_a_closed_gate_attaches_no_guidance(
    db_uri: str, runtime: FactoryRuntime, flag: dict[str, bool], gate: str
) -> None:
    project_id = _project(db_uri, runtime, opted_in=gate != "not-opted-in")
    reviewer = runtime.identities.create_identity(
        project_id, actor_user_id=None, name="Reviewer", instructions="Review every PR."
    )
    flag["on"] = gate != "flag-off"
    provider = FactoryInstructionsProvider(runtime)
    # Neither a role nor a plain project session gets anything.
    for identity_id in (LEAD_IDENTITY_UUID, reviewer.id, None):
        assert provider.current_instructions(_session(project_id, identity_id)) is None

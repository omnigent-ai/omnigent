"""REST API routes for projects (``/v1/projects``).

Projects are first-class, owner-private containers that group sessions (see
``designs/PROJECTS_PRD.md``). These endpoints let the web UI create empty
projects, list them, rename them, and delete them. Session membership
(filing a session into a project) is managed on the sessions API via the
conversation store's ``project_id``.

Because projects are owner-private and carry no ACL of their own, every handler
scopes to the requesting user: a caller only ever sees and mutates their own
projects. In single-user mode (no auth provider) the owner is ``None`` and all
projects share that scope.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import re
import time
import uuid
from collections.abc import Awaitable, Callable
from typing import TYPE_CHECKING, Any

from fastapi import APIRouter, Query, Request
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from omnigent.db.utils import shared_read_scope
from omnigent.entities import Project
from omnigent.entities.mandate_sections import proposal_is_stale, proposal_target, text_hash
from omnigent.entities.project import (
    PROJECT_IDENTITY_INSTRUCTIONS_MAX_BYTES,
    PROJECT_IDENTITY_LABEL_KEY,
    SETUP_REPLACED_MESSAGE,
    IdentityProposal,
    MandateProposal,
    ProjectIdentity,
    ProjectShare,
    SetupPartChanged,
    SetupProposal,
    SetupRole,
    normalize_project_description,
)
from omnigent.entities.project_ticket import CommentOnTicket, TicketActor, UpdateTicketStages
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.runner.identity import (
    ORCHESTRATION_SOURCE_HEADER,
    RUNNER_TUNNEL_TOKEN_HEADER,
    token_bound_runner_id,
)
from omnigent.server import session_live_state
from omnigent.server.auth import RESERVED_USER_LOCAL, RESERVED_USER_PUBLIC, AuthProvider
from omnigent.server.board_readers import validate_board_readers
from omnigent.server.permissions import acts_as_admin
from omnigent.server.persona_mentions import Mention, PersonaMentionTargets
from omnigent.server.product_approval import OWNER_ONLY_CONFIG_KEYS
from omnigent.server.project_agents import create_role_agent
from omnigent.server.project_identities import (
    ORCHESTRATOR_IDENTITY_ID,
    IdentitySessionState,
    identity_response,
    identity_session_state,
    identity_session_states,
    orchestrator_identity_response,
    read_identity_session_states,
    session_state_of,
)
from omnigent.server.project_main_session import (
    MainSessionState,
    ProjectSessionCreator,
    create_initial_main_session,
    creation_id,
    creation_key,
    default_project_agent_id,
    expected_main_id,
    main_session_state,
    main_session_states,
    project_session_payload,
    read_main_session_state,
    validate_main_assignment,
)
from omnigent.server.project_router import (
    LEAD_IDENTITY_ID,
    LEAD_NAME,
    choose_router,
    lead_present,
)
from omnigent.server.reviewer_identities import validate_reviewer_identities
from omnigent.server.role_session_modes import (
    ROLE_SESSION_CREATE_STATE,
    refuse_stored_skip_modes,
)
from omnigent.server.role_side_chat import refuse_role_side_chat
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._session_create_validation import agent_owner_id
from omnigent.server.routes.scheduled_task_permissions import (
    refuse_agent_without_source,
    request_from_agent,
)
from omnigent.server.routes.sessions import announce_projects_changed
from omnigent.server.schemas import (
    ApplySetupRequest,
    CreateProjectRequest,
    ImportSetupRequest,
    ProjectIdentityBranchRequest,
    ProjectIdentityBranchResponse,
    ProjectIdentityRequest,
    ProjectIdentitySessionRequest,
    ProjectOrderRequest,
    ProjectOrderResponse,
    ProjectRoutingRequest,
    ProposeIdentityChangeRequest,
    ProposeMandateRequest,
    ProposeSetupRequest,
    RejectSetupRequest,
    RetireIdentityRequest,
    ShareProjectRequest,
    UpdateProjectRequest,
    UpdateProjectShareRequest,
)
from omnigent.server.session_orchestration import require_named_source_private
from omnigent.server.setup_notices import SETUP_UPDATE, setup_update_text
from omnigent.server.slack_responder import channel_is_members_only
from omnigent.server.stale_runner_refresh import TextChange, recycle_stale_sessions_soon
from omnigent.server.usage_events import record_usage_event
from omnigent.stores.agent_store import AgentStore
from omnigent.stores.artifact_store import ArtifactStore
from omnigent.stores.conversation_store import ConversationStore
from omnigent.stores.inbox_item_store import InboxItemStore
from omnigent.stores.permission_store import PermissionStore
from omnigent.stores.project_store import ProjectOrderPreference, ProjectStore, apply_project_order
from omnigent.stores.project_store.access import same_user_id
from omnigent.stores.project_store.sqlalchemy_store import (
    normalize_identity_name,
    normalize_mandate,
)
from omnigent.stores.project_ticket_store import stage_document_hash
from omnigent.util.uuid import InvalidUuidError, normalize_uuid, uuid_to_bytes

if TYPE_CHECKING:
    from omnigent.stores.project_ticket_store import ProjectTicketStore

logger = logging.getLogger(__name__)

_DEFAULT_PROJECT_PAGE = 50
# Seconds before retrying a failed restore of an identity's session (e.g. no host online).
_HEAL_RETRY_SECONDS = 60.0
_MAX_PROJECT_PAGE = 200
# Grants checked on the Lead's session; past this the team read is refused, not truncated.
_AUDIENCE_GRANT_LIMIT = 500


def _to_response(project: Project) -> dict[str, Any]:
    """Convert a :class:`Project` entity to a ``ProjectObject`` response dict.

    :param project: The entity to convert.
    :returns: Dict matching the :class:`ProjectObject` shape.
    """
    return {
        "id": project.id,
        "object": "project",
        "name": project.name,
        "created_at": project.created_at,
        "updated_at": project.updated_at,
        "config": project.config,
        "mandate": project.mandate,
        "mandate_proposals": [
            _proposal_response(entry, project.mandate) for entry in project.mandate_proposals
        ],
        "description": project.description,
        "main_session_id": project.main_session_id,
        "owner_user_id": project.user_id,
        # Deprecated response alias; remove in 0.25.0.
        "orchestrator_session_id": project.main_session_id,
        "router_identity_id": project.router_identity_id,
        "lead_removed": project.lead_removed,
    }


def _proposal_response(proposal: MandateProposal, mandate: str | None) -> dict[str, Any]:
    """Serialize a pending proposal as a ``MandateProposalObject`` against the current mandate."""
    return {
        "id": proposal.id,
        "text": proposal.text,
        "created_at": proposal.created_at,
        "session_id": proposal.session_id,
        "mode": proposal.mode,
        "section": proposal.section,
        "current_text": proposal_target(mandate, proposal),
        "stale": proposal_is_stale(mandate, proposal),
    }


def _identity_proposal_response(
    proposal: IdentityProposal,
    live: str | None,
    *,
    identity_name: str | None,
    proposed_by: str | None,
) -> dict[str, Any]:
    """Serialize a pending proposal as an ``IdentityProposalObject`` against its live text."""
    return {
        "id": proposal.id,
        "identity_id": proposal.identity_id,
        "identity_name": identity_name if live is not None else None,
        "instructions": proposal.instructions,
        "current_instructions": live,
        "reason": proposal.reason,
        "stale": live is None or text_hash(live) != proposal.base_hash,
        "created_at": proposal.created_at,
        "created_by": proposal.created_by,
        "session_id": proposal.session_id,
        "proposed_by": proposed_by,
        "ticket_id": proposal.ticket_id,
    }


def _share_response(share: ProjectShare) -> dict[str, Any]:
    """Serialize a share as a ``ProjectShareObject``."""
    return {
        "object": "project.share",
        "user_id": share.user_id,
        "created_at": share.created_at,
        "created_by": share.created_by,
        "role": share.role,
    }


def _refuse_agent_share_write(request: Request) -> None:
    """Sharing is a person's decision: agent tools may never add, change or revoke a share.

    An agent's runner carries a source or a runner token header; either one refuses.
    """
    if (
        ORCHESTRATION_SOURCE_HEADER in request.headers
        or RUNNER_TUNNEL_TOKEN_HEADER in request.headers
    ):
        raise OmnigentError(
            "Agents can't change who has access to a project", code=ErrorCode.FORBIDDEN
        )


def _is_throwaway_project_name(name: str) -> bool:
    """Whether ``name`` marks a disposable verification project."""
    return name.startswith("zz-") or "throwaway" in name.lower()


def _refuse_owner_config_write(
    request: Request,
    requested: dict[str, Any] | None,
    current: dict[str, Any] | None,
    *,
    is_owner: bool,
) -> None:
    """The landing queue, product approvers, board readers and reviewers are the owner's own.

    Agents and other members of a shared project are refused when they change them.
    """
    if requested is None:
        return
    changed = [
        key for key in OWNER_ONLY_CONFIG_KEYS if requested.get(key) != (current or {}).get(key)
    ]
    if changed and (is_agent_call(request) or not is_owner):
        raise OmnigentError(
            "Only the project owner can change " + ", ".join(f"`{key}`" for key in changed),
            code=ErrorCode.FORBIDDEN,
        )


# Settings that decide whether the project's agents keep memory; only people change them.
MEMORY_SETTING_KEYS = ("memory", "memory_review")


def _refuse_agent_memory_setting_write(
    request: Request, requested: dict[str, Any] | None, current: dict[str, Any] | None
) -> None:
    """Agents can't turn a project's memory or its memory review on or off."""
    if requested is None or not is_agent_call(request):
        return
    changed = [
        key for key in MEMORY_SETTING_KEYS if requested.get(key) != (current or {}).get(key)
    ]
    if changed:
        raise OmnigentError(
            "Only a person on the project can change " + ", ".join(f"`{k}`" for k in changed),
            code=ErrorCode.FORBIDDEN,
        )


# Session settings that decide what runs in the owner's own Lead and persona sessions.
OWNER_SESSION_CONFIG_KEYS = ("agent_id", "harness", "permission_mode", "terminal_launch_args")


def _refuse_member_session_config_write(
    requested: dict[str, Any] | None, current: dict[str, Any] | None, *, is_owner: bool
) -> None:
    """Only the owner picks the agent and launch permissions of sessions that run as them.

    The Lead and personas run as the owner (the Lead with full access), so a member
    choosing their agent would choose what runs unprompted as someone else. Members
    still edit model and effort, and may resend these keys unchanged.
    """
    if requested is None or is_owner:
        return
    changed = [
        key for key in OWNER_SESSION_CONFIG_KEYS if requested.get(key) != (current or {}).get(key)
    ]
    if changed:
        raise OmnigentError(
            "Only the project owner can change " + ", ".join(f"`{key}`" for key in changed),
            code=ErrorCode.FORBIDDEN,
        )


def _refuse_answering_role_write(
    requested: dict[str, Any] | None, current: dict[str, Any] | None
) -> None:
    """Which role answers Slack changes only in Slack settings, where its checks run."""
    from omnigent.server.slack_responder import (
        ANSWERING_ROLE_CONFIG_KEY,
        MEMBERS_ONLY_CONFIG_KEY,
    )

    if requested is None:
        return
    for key in (ANSWERING_ROLE_CONFIG_KEY, MEMBERS_ONLY_CONFIG_KEY):
        if requested.get(key) != (current or {}).get(key):
            raise OmnigentError(
                "Change the project's Slack answers in Project settings → Slack",
                code=ErrorCode.FORBIDDEN,
            )


def _refuse_member_agent_choice(project: Project, user_id: str | None, changed: bool) -> None:
    """A member can't choose the agent of the Lead or a persona, which run as the owner."""
    if changed and project.user_id != user_id:
        raise OmnigentError(
            "Only the project owner can choose the agent of the Lead or a persona",
            code=ErrorCode.FORBIDDEN,
        )


def is_agent_call(request: Request) -> bool:
    """Whether an agent's runner made the call: it carries a source or a runner token header.

    Either header is enough. An agent that leaves off its source header and sends only
    its runner token is still an agent, never the person it runs for.
    """
    return request_from_agent(request)


def _refuse_agent_mandate_write(request: Request, mandate: str | None) -> None:
    """Keep the mandate person-written: agents it bounds may only propose changes.

    :param request: The incoming request; agent tools mark theirs with
        :data:`ORCHESTRATION_SOURCE_HEADER`.
    :param mandate: The requested mandate, or ``None`` when unchanged.
    :raises OmnigentError: 403 for an agent-originated mandate write.
    """
    if mandate is not None and is_agent_call(request):
        raise OmnigentError(
            "Agents can't change a project's mandate; propose an addition "
            "with sys_project_mandate_propose instead",
            code=ErrorCode.FORBIDDEN,
        )


def _bound_lead_session(
    request: Request, project: Project, conversation_store: ConversationStore | None
) -> bool:
    """Whether the calling agent is proven to run in the project's current Lead session."""
    return _bound_to_session(request, project.main_session_id, conversation_store)


def _bound_to_session(
    request: Request, target_session_id: str | None, conversation_store: ConversationStore | None
) -> bool:
    """Whether the calling agent is proven to run in *target_session_id*.

    The source header only names a session. The proof is the runner tunnel token,
    a per-runner secret the server issued: it must derive the runner bound to the
    named session, and that session (or the root it runs under) must be the
    target, as with an agent rolling itself over.
    """
    source_id = normalize_uuid(request.headers.get(ORCHESTRATION_SOURCE_HEADER))
    token = (request.headers.get(RUNNER_TUNNEL_TOKEN_HEADER) or "").strip()
    if not source_id or not token or conversation_store is None or not target_session_id:
        return False
    session = conversation_store.get_conversation(source_id)
    if session is None or session.archived:
        return False
    root = session
    if session.root_conversation_id and session.root_conversation_id != session.id:
        root = conversation_store.get_conversation(session.root_conversation_id)
    if root is None or root.id != target_session_id or root.archived:
        return False
    runner_id = token_bound_runner_id(token)
    return runner_id in {session.runner_id, root.runner_id}


def refuse_unless_owner_or_lead(
    request: Request,
    project: Project | None,
    refused: OmnigentError,
    *,
    user_id: str | None,
    conversation_store: ConversationStore | None,
) -> str | None:
    """Allow a write only from the project owner or the project's current Lead session.

    A call made by an agent's runner (it carries a source or runner token header)
    passes only when the server can bind it to the current Lead session; an
    agent that omits its source header is refused rather than treated as the owner.

    :param project: The stored project, or ``None`` on create (agents are refused then).
    :param refused: The error to raise when the caller may not write.
    :returns: The Lead session's ID for an agent call, else ``None``.
    :raises OmnigentError: *refused* for a shared member or an agent outside the Lead's session.
    """
    agent_call = (
        ORCHESTRATION_SOURCE_HEADER in request.headers
        or RUNNER_TUNNEL_TOKEN_HEADER in request.headers
    )
    if agent_call and (
        project is None or not _bound_lead_session(request, project, conversation_store)
    ):
        raise refused
    if project is not None and project.user_id != user_id:
        raise refused
    return normalize_uuid(request.headers.get(ORCHESTRATION_SOURCE_HEADER)) if agent_call else None


def _refuse_description_write(
    request: Request,
    project: Project | None,
    description: str | None,
    *,
    user_id: str | None,
    conversation_store: ConversationStore | None,
) -> None:
    """Keep the description the owner's or the Lead's: members and other agents only read it.

    :param project: The stored project, or ``None`` on create (agents may not set it then).
    :param description: The requested description, or ``None`` when unchanged.
    :raises OmnigentError: 403 for a shared member or an agent outside the Lead's session,
        400 for an oversized description.
    """
    if description is None:
        return
    normalize_project_description(description)
    refuse_unless_owner_or_lead(
        request,
        project,
        OmnigentError(
            "Only the project owner or its Lead can change the project description",
            code=ErrorCode.FORBIDDEN,
        ),
        user_id=user_id,
        conversation_store=conversation_store,
    )


# The project file, an HTML page, that the project opens on in place of its board.
HOME_PAGE_CONFIG_KEY = "home_page"


def _refuse_home_page_write(
    request: Request,
    project: Project | None,
    requested: dict[str, Any] | None,
    current: dict[str, Any] | None,
    *,
    user_id: str | None,
    conversation_store: ConversationStore | None,
) -> None:
    """Only the owner or the project's Lead picks the page the project opens on.

    :param project: The stored project, or ``None`` on create (agents may not set it then).
    :raises OmnigentError: 400 for a value that isn't a file ID, 403 for a shared member
        or an agent outside the Lead's session.
    """
    if requested is None:
        return
    value = requested.get(HOME_PAGE_CONFIG_KEY)
    if value == (current or {}).get(HOME_PAGE_CONFIG_KEY):
        return
    if value is not None:
        try:
            valid = isinstance(value, str) and uuid_to_bytes(value).hex() == value
        except InvalidUuidError:
            valid = False
        if not valid:
            raise OmnigentError(
                f"`{HOME_PAGE_CONFIG_KEY}` must be a project file's ID",
                code=ErrorCode.INVALID_INPUT,
            )
    refuse_unless_owner_or_lead(
        request,
        project,
        OmnigentError(
            "Only the project owner or its Lead can choose the project's Home page",
            code=ErrorCode.FORBIDDEN,
        ),
        user_id=user_id,
        conversation_store=conversation_store,
    )


async def _record_role_event(
    request: Request,
    project: Project,
    user_id: str | None,
    name: str,
    identity_id: str,
    body: Any,
) -> None:
    """Record a role edit or removal: who made it and which fields changed, never their values."""
    source = normalize_uuid(request.headers.get(ORCHESTRATION_SOURCE_HEADER))
    fields = sorted(body.model_fields_set) if body is not None else []
    await record_usage_event(
        request.app,
        name,
        project_id=project.id,
        user_id=None if source else (user_id or RESERVED_USER_LOCAL),
        session_id=source,
        subject_id=identity_id,
        props={"fields": fields} if fields else None,
    )


# Roles the mandate requires; only the owner may retire them.
_OWNER_RETIRED_ROLE_NAMES = frozenset({"reviewer", "merger"})


def _roles_naming(
    name: str, project: Project, identities: list[ProjectIdentity]
) -> list[dict[str, str]]:
    """The live roles, the Lead's charter included, whose instructions still name *name*."""
    words = name.split()
    if not words:
        return []
    pattern = re.compile(
        r"(?<!\w)" + r"\s+".join(re.escape(word) for word in words) + r"(?!\w)", re.IGNORECASE
    )
    named = (
        [{"id": LEAD_IDENTITY_ID, "name": LEAD_NAME}]
        if pattern.search(project.lead_charter or "")
        else []
    )
    named += [
        {"id": identity.id, "name": identity.name}
        for identity in identities
        if identity.name.casefold() != name.casefold() and pattern.search(identity.instructions)
    ]
    return named


def _retired_summary(
    retired: dict[str, Any], project: Project, identities: list[ProjectIdentity]
) -> dict[str, Any]:
    """What a listing shows of a retired role, with the live roles that still name it."""
    summary = {
        key: retired.get(key) for key in ("id", "name", "retired_at", "retired_by", "reason")
    }
    summary["named_by"] = _roles_naming(retired.get("name") or "", project, identities)
    return summary


def _retired_roles(project: Project, identities: list[ProjectIdentity]) -> list[dict[str, Any]]:
    """The project's retired roles, most recently retired first."""
    rows = [_retired_summary(row, project, identities) for row in project.retired_roles.values()]
    return sorted(rows, key=lambda row: row.get("retired_at") or 0, reverse=True)


def _open_assigned_titles(tickets: Any, project: Project, name: str) -> list[str]:
    """Titles of tickets assigned to *name* that aren't in a completed stage."""
    stages = tickets.stages(project.id, user_id=project.user_id)["stages"]
    done = {stage["id"] for stage in stages if stage.get("is_complete")}
    wanted = name.strip().casefold()
    titles: list[str] = []
    after: str | None = None
    while True:
        page = tickets.list(project.id, user_id=project.user_id, after=after, limit=100)
        for ticket in page.get("data", []):
            assignee = next(
                (
                    label.get("value")
                    for label in ticket.get("labels") or []
                    if label.get("key") == "assignee"
                ),
                None,
            )
            if (
                isinstance(assignee, str)
                and assignee.strip().casefold() == wanted
                and ticket.get("stage_id") not in done
            ):
                titles.append(ticket.get("title") or ticket["id"])
        if not page.get("has_more"):
            return titles
        after = page.get("last_id")


def role_summary_line(instructions: str) -> str:
    """A role's first sentence, at most 200 characters, as its one-line summary."""
    text = " ".join(instructions.split())
    sentence = re.split(r"(?<=[.!?])\s", text, maxsplit=1)[0] if text else ""
    return sentence if len(sentence) <= 200 else f"{sentence[:199].rstrip()}…"


def _part_label(result: dict[str, Any]) -> str:
    """How the summary names a part, e.g. ``"the edited mandate"`` or ``"QA (persona edited)"``.

    Neutral wording, since the Lead reads the same line as the person.
    """
    if result["item"] != "role":
        return f"the {'edited ' if result.get('edited') else ''}{result['item']}"
    notes = [
        *([f"renamed from {result['proposed_name']}"] if result.get("proposed_name") else []),
        *(["persona edited"] if result.get("persona_edited") else []),
    ]
    return f"{result['name']} ({', '.join(notes)})" if notes else result["name"]


def _listed(labels: list[str]) -> str:
    """``"A"``, ``"A and B"`` or ``"A, B and C"``."""
    return labels[0] if len(labels) == 1 else f"{', '.join(labels[:-1])} and {labels[-1]}"


def setup_outcome_summary(results: list[dict[str, Any]]) -> str:
    """The setup update's one-line summary, e.g. ``"Accepted QA and the mandate."``."""
    applied = [_part_label(result) for result in results if result["status"] == "applied"]
    missed = [_part_label(result) for result in results if result["status"] in ("failed", "stale")]
    sentences = [
        *([f"Accepted {_listed(applied)}."] if applied else []),
        *([f"Couldn't apply {_listed(missed)}."] if missed else []),
    ]
    return " ".join(sentences) or "Applied nothing."


def setup_outcome_text(results: list[dict[str, Any]], *, live: bool = False) -> str:
    """What the proposing Lead hears after the owner applies its setup, one line per item.

    :param live: The owner accepted only these parts of the Lead's live setup; the rest wait.
    """
    lines = []
    for result in results:
        label = result["name"] if result["item"] == "role" else result["item"]
        notes = [
            *([f"renamed from {result['proposed_name']}"] if result.get("proposed_name") else []),
            *(["persona edited by the owner"] if result.get("persona_edited") else []),
            *(["as the owner edited it"] if result.get("edited") else []),
            *([result["detail"]] if result.get("detail") else []),
        ]
        detail = f" ({'; '.join(notes)})" if notes else ""
        lines.append(f"- {label}: {result['status']}{detail}")
    edited = any(
        result.get(key)
        for result in results
        for key in ("proposed_name", "persona_edited", "edited")
    )
    owner_wording = (
        " Edited parts are in the owner's own words: treat them as final, and don't propose "
        "your earlier text again."
        if edited
        else ""
    )
    if live:
        detail = (
            "The project owner accepted parts of your setup proposal in the Team panel:\n"
            + "\n".join(lines)
            + "\nWhat was applied is in effect now, so leave it out of your next update."
            + owner_wording
            + " For anything stale or failed, say why and propose it again if it's still "
            "wanted. Acknowledge it in one line, then carry on with the setup."
        )
    else:
        detail = (
            "The project owner applied your setup proposal. Each part:\n"
            + "\n".join(lines)
            + "\n"
            + owner_wording.strip()
            + ("\n" if owner_wording else "")
            + "Tell them in chat what is now set up. For anything stale or failed, say why "
            "and propose it again if it's still wanted. Then offer to file the first tickets."
        )
    return setup_update_text(setup_outcome_summary(results), detail)


# The project description, as the Lead's setup snapshot carries it.
SETUP_SNAPSHOT_DESCRIPTION_MAX_CHARS = 1_200

# Another accept or reject took every chosen part of a live setup first.
SETUP_ALREADY_DECIDED = "Those parts of the setup were already accepted or rejected"


def setup_rejected_text(roles: list[str], parts: list[str], note: str | None) -> str:
    """What the proposing Lead hears when the owner rejects roles and parts of its setup."""
    said = ""
    if note and note.strip():
        said = f' Their note: "{note.strip()}"' + ("" if note.strip()[-1] in ".!?" else ".")
    items = [*roles, *parts]
    return setup_update_text(
        f"Rejected {_listed([*roles, *(f'the {part}' for part in parts)])}.",
        f"The project owner rejected from your setup proposal: {', '.join(items)}.{said} "
        "Leave these out of your next update unless the owner asks for them again, and fix "
        "any pending part that mentions a rejected role. Ask what they'd like instead if it "
        "isn't clear, then carry on with the setup.",
    )


SETUP_DISMISSED_TEXT = setup_update_text(
    "Ended the setup.",
    "The project owner dismissed your setup proposal, ending the setup. Anything "
    "still waiting was dropped without being applied; what they accepted earlier "
    "stays. Ask them in chat what they'd like to change before proposing again.",
)


def create_projects_router(
    project_store: ProjectStore,
    auth_provider: AuthProvider | None = None,
    conversation_store: ConversationStore | None = None,
    permission_store: PermissionStore | None = None,
    create_session: ProjectSessionCreator | None = None,
    register_mention_targets: Callable[[PersonaMentionTargets], None] | None = None,
    agent_store: AgentStore | None = None,
    artifact_store: ArtifactStore | None = None,
    inbox_item_store: InboxItemStore | None = None,
    ticket_store: ProjectTicketStore | None = None,
) -> APIRouter:
    """Build the projects router (``/v1/projects``).

    :param project_store: The store backing project persistence.
    :param auth_provider: Auth provider used to identify the requesting user.
        ``None`` in single-user mode (owner scope is ``None``).
    :param conversation_store: Resolves the calling session an agent tool names.
    :param permission_store: Checks whether that session is shared with edit access.
    :param agent_store: Stores each role's project agent; ``None`` keeps roles on their base.
    :param artifact_store: Holds the project agents' bundles.
    :param ticket_store: Lets a resolved persona proposal post the owner's note on
        the ticket that asked for it; ``None`` skips the note.
    :returns: A configured :class:`APIRouter`.
    """
    router = APIRouter()

    def project_body(
        project: Project,
        viewer: str | None,
        identities: list[ProjectIdentity],
        state: MainSessionState,
    ) -> dict[str, Any]:
        router_choice = choose_router(project, identities)
        return {
            **_to_response(project),
            "router": {"identity_id": router_choice.identity_id, "name": router_choice.name},
            "shared": project.user_id != viewer,
            "main_session_state": state,
        }

    async def response(project: Project, viewer: str | None) -> dict[str, Any]:
        identities = await asyncio.to_thread(
            project_store.list_identities, project.id, user_id=project.user_id
        )
        state = await main_session_state(project, conversation_store, permission_store)
        return project_body(project, viewer, identities, state)

    async def responses(projects: list[Project], viewer: str | None) -> list[dict[str, Any]]:
        """:func:`response` for each listed project, its per-project reads batched."""
        identities = await asyncio.to_thread(project_store.identities_by_project, projects)
        states = await main_session_states(projects, conversation_store, permission_store)
        return [
            project_body(project, viewer, identities.get(project.id, []), states[project.id])
            for project in projects
        ]

    async def _require_private_source(request: Request, user_id: str | None) -> None:
        """Refuse an agent-tool write whose calling session is shared with edit access."""
        if conversation_store is not None:
            await asyncio.to_thread(
                require_named_source_private,
                request,
                user_id,
                conversation_store,
                permission_store,
            )

    async def _refuse_role_side_chat(request: Request, user_id: str | None, action: str) -> None:
        """Refuse a coordination write from a side chat of the Lead or an identity."""
        if conversation_store is not None:
            await asyncio.to_thread(
                refuse_role_side_chat,
                request,
                action=action,
                user_id=user_id,
                conversations=conversation_store,
                projects=project_store,
            )

    @router.post("/projects")
    async def create_project(
        request: Request,
        body: CreateProjectRequest,
    ) -> dict[str, Any]:
        """Create a project and its ordinary main session for the caller.

        :param request: The incoming request, used to identify the user.
        :param body: Project payload (name).
        :returns: The created project as a serialized dict.
        :raises OmnigentError: 401 if unauthenticated in multi-user mode, 409
            if the caller already has a project with this name.
        """
        user_id = require_user(request, auth_provider)
        await _require_private_source(request, user_id)
        _refuse_agent_mandate_write(request, body.mandate)
        _refuse_description_write(
            request, None, body.description, user_id=user_id, conversation_store=None
        )
        _refuse_owner_config_write(request, body.config, None, is_owner=True)
        refuse_stored_skip_modes(body.config, None)
        _refuse_agent_memory_setting_write(request, body.config, None)
        _refuse_home_page_write(
            request, None, body.config, None, user_id=user_id, conversation_store=None
        )
        validate_board_readers(body.config, None)
        validate_reviewer_identities(body.config)
        key = creation_key(request) if "Idempotency-Key" in request.headers else None
        project_id = creation_id("project", user_id, key) if key else uuid.uuid4().hex
        project = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
        created_here = False
        if project is None:
            try:
                project = await asyncio.to_thread(
                    project_store.create,
                    project_id,
                    body.name,
                    user_id,
                    body.config,
                    body.mandate,
                    description=body.description,
                )
                created_here = True
            except (IntegrityError, OmnigentError) as exc:
                if isinstance(exc, OmnigentError) and exc.code != ErrorCode.ALREADY_EXISTS:
                    raise
                # A concurrent retry may have inserted this exact operation's row.
                project = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
                if project is None:
                    raise
        try:
            project = await create_initial_main_session(
                request,
                project,
                projects=project_store,
                create_session=create_session,
            )
        except Exception as exc:
            if created_here and not (
                isinstance(exc, OmnigentError) and exc.code == ErrorCode.CONFLICT
            ):
                # Roll back validation failures, never a bound chat or a concurrent winner.
                with contextlib.suppress(OmnigentError):
                    await asyncio.to_thread(
                        project_store.delete, project.id, user_id=user_id, require_no_main=True
                    )
            raise
        # Push the change to the owner's other connected clients so their
        # sidebars pick up the new folder without a reload.
        announce_projects_changed(user_id)
        return await response(project, user_id)

    @router.get("/projects")
    async def list_projects(
        request: Request,
        limit: int | None = Query(default=None, ge=1, le=_MAX_PROJECT_PAGE),
        after: str | None = None,
    ) -> dict[str, Any]:
        """List the caller's projects.

        Without ``limit`` or ``after`` this returns every project in the
        caller's display order, as the sidebar needs. With either, it returns
        one creation-ordered page.

        :param request: The incoming request, used to identify the user.
        :param limit: Page size, e.g. ``50``.
        :param after: The previous page's ``last_id``.
        :returns: ``{"object": "list", "data": [...]}``, plus ``first_id``,
            ``last_id`` and ``has_more`` for a page.
        :raises OmnigentError: 401 if unauthenticated in multi-user mode, 400
            for an unknown ``after``.
        """
        user_id = require_user(request, auth_provider)
        if limit is not None or after is not None:
            try:
                page, has_more = await asyncio.to_thread(
                    project_store.list_page,
                    user_id=user_id,
                    limit=limit or _DEFAULT_PROJECT_PAGE,
                    after_id=after,
                )
            except ValueError as exc:
                raise OmnigentError(str(exc), code=ErrorCode.INVALID_INPUT) from exc
            return {
                "object": "list",
                "data": await responses(page, user_id),
                "first_id": page[0].id if page else None,
                "last_id": page[-1].id if page else None,
                "has_more": has_more,
            }

        def read_projects() -> list[Project]:
            return apply_project_order(
                project_store.list(user_id=user_id),
                project_store.get_order(user_id=user_id),
                project_id=lambda p: p.id,
                project_name=lambda p: p.name,
            )

        projects = await asyncio.to_thread(read_projects)
        return {"object": "list", "data": await responses(projects, user_id)}

    @router.get(
        "/projects/order", response_model=None, responses={200: {"model": ProjectOrderResponse}}
    )
    async def get_project_order(request: Request) -> ProjectOrderPreference:
        """Read the caller's custom order."""
        user_id = require_user(request, auth_provider)
        return await asyncio.to_thread(project_store.get_order_preference, user_id=user_id)

    @router.put(
        "/projects/order", response_model=None, responses={200: {"model": ProjectOrderResponse}}
    )
    async def save_project_order(
        request: Request, body: ProjectOrderRequest
    ) -> ProjectOrderPreference:
        """Save the caller's order and notify their connected clients."""
        user_id = require_user(request, auth_provider)
        preference = await asyncio.to_thread(
            project_store.save_order, body.ordered_project_ids, user_id=user_id
        )
        announce_projects_changed(user_id)
        return preference

    @router.get("/projects/{project_id}")
    async def get_project(request: Request, project_id: str) -> dict[str, Any]:
        """Return one of the caller's projects.

        :param request: The incoming request, used to identify the user.
        :param project_id: The project to fetch.
        :returns: The project as a serialized dict.
        :raises OmnigentError: 401 if unauthenticated, 404 if not found / not
            owned by the caller.
        """
        user_id = require_user(request, auth_provider)
        project = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
        if project is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        return await response(project, user_id)

    @router.patch("/projects/{project_id}")
    async def update_project(
        request: Request,
        project_id: str,
        body: UpdateProjectRequest,
    ) -> dict[str, Any]:
        """Update one of the caller's projects (e.g. rename).

        :param request: The incoming request, used to identify the user.
        :param project_id: The project to update.
        :param body: Fields to change; ``None`` fields are left unchanged.
        :returns: The updated project as a serialized dict.
        :raises OmnigentError: 401 if unauthenticated, 404 if not found / not
            owned, 409 if the new name collides with another of the caller's
            projects.
        """
        user_id = require_user(request, auth_provider)
        await _require_private_source(request, user_id)
        await _refuse_role_side_chat(request, user_id, "Editing the project")
        _refuse_agent_mandate_write(request, body.mandate)
        if body.description is not None:
            current = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
            if current is None:
                raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
            await asyncio.to_thread(
                _refuse_description_write,
                request,
                current,
                body.description,
                user_id=user_id,
                conversation_store=conversation_store,
            )
        if body.config is not None:
            stored = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
            is_owner = stored is None or stored.user_id == user_id
            _refuse_owner_config_write(
                request, body.config, stored.config if stored else None, is_owner=is_owner
            )
            _refuse_member_session_config_write(
                body.config, stored.config if stored else None, is_owner=is_owner
            )
            refuse_stored_skip_modes(body.config, stored.config if stored else None)
            _refuse_agent_memory_setting_write(
                request, body.config, stored.config if stored else None
            )
            _refuse_home_page_write(
                request,
                stored,
                body.config,
                stored.config if stored else None,
                user_id=user_id,
                conversation_store=conversation_store,
            )
            _refuse_answering_role_write(body.config, stored.config if stored else None)
            validate_board_readers(body.config, project_id)
            validate_reviewer_identities(body.config)
        session_id = None
        if body.main_session_id is not None:
            current = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
            if current is None or conversation_store is None:
                raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
            session_id = await validate_main_assignment(
                current, body.main_session_id, conversation_store, permission_store
            )
        # A Mandate edit reaches sessions on older runners only by relaunching them.
        mandate_before = (
            await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
            if body.mandate is not None
            else None
        )
        project = await asyncio.to_thread(
            project_store.update,
            project_id,
            user_id=user_id,
            name=body.name,
            config=body.config,
            mandate=body.mandate,
            main_session_id=session_id,
            expected_main_session_id=expected_main_id(body.expected_main_session_id),
        )
        if project is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        if body.description is not None and body.description.strip() != (
            project.description or ""
        ):
            project = await asyncio.to_thread(
                project_store.set_description,
                project_id,
                user_id=user_id,
                description=body.description,
            )
        if mandate_before is not None and (mandate_before.mandate or "") != (
            project.mandate or ""
        ):
            refresh_stale_sessions(request, project, TextChange())
        # A rename/config change is only ever seen by other connected clients
        # (another tab, the mobile app) if it is pushed; nothing else refreshes
        # their projects cache until a full reload.
        announce_projects_changed(user_id)
        return await response(project, user_id)

    @router.post("/projects/{project_id}/mandate/proposals")
    async def propose_mandate_addition(
        request: Request, project_id: str, body: ProposeMandateRequest
    ) -> dict[str, Any]:
        """Queue a mandate addition for the owner; agents may propose but never apply one.

        :param request: The incoming request; an agent tool's names its session.
        :param project_id: The project whose mandate the addition extends.
        :param body: The proposed text.
        :returns: ``{"proposal": ..., "project": ...}``.
        :raises OmnigentError: 404 if not found / not owned, 400 for blank or
            oversized text, 409 when the pending list is full.
        """
        user_id = require_user(request, auth_provider)
        await _require_private_source(request, user_id)
        await _refuse_role_side_chat(request, user_id, "Proposing mandate changes")
        source = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
        try:
            source_session = uuid_to_bytes(source).hex() if source else None
        except (InvalidUuidError, ValueError):
            source_session = None
        result = await asyncio.to_thread(
            project_store.propose_mandate_addition,
            project_id,
            body.text,
            user_id=user_id,
            session_id=source_session,
            mode=body.mode,
            section=body.section,
        )
        if result is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        project, proposal = result
        if source_session is not None:
            # The owner must accept or dismiss it, so the proposing session needs their eyes.
            session_live_state.raise_attention(source_session)
        announce_projects_changed(user_id)
        return {
            "proposal": _proposal_response(proposal, project.mandate),
            "project": await response(project, user_id),
        }

    def refresh_stale_sessions(request: Request, project: Project, change: TextChange) -> None:
        """Relaunch, once idle, sessions whose runner can't bring them this edit."""
        if conversation_store is not None:
            recycle_stale_sessions_soon(
                request.app, project, change, conversations=conversation_store, template=request
            )

    async def resolve_proposal(
        request: Request, project_id: str, proposal_id: str, *, accept: bool
    ) -> dict[str, Any]:
        user_id = require_user(request, auth_provider)
        if is_agent_call(request):
            raise OmnigentError(
                "Agents can't accept or dismiss a mandate proposal; a person must",
                code=ErrorCode.FORBIDDEN,
            )
        project = await asyncio.to_thread(
            project_store.resolve_mandate_proposal,
            project_id,
            proposal_id,
            user_id=user_id,
            accept=accept,
        )
        if project is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        if accept:
            refresh_stale_sessions(request, project, TextChange())
        announce_projects_changed(user_id)
        return await response(project, user_id)

    @router.post("/projects/{project_id}/mandate/proposals/{proposal_id}/accept")
    async def accept_mandate_proposal(
        request: Request, project_id: str, proposal_id: str
    ) -> dict[str, Any]:
        """Apply a pending proposal to the mandate. Owner only, never an agent tool.

        :returns: The updated project.
        :raises OmnigentError: 403 for an agent request, 404 for an unknown
            project or proposal, 400 when the mandate would exceed its limit,
            409 when a replacement is stale.
        """
        return await resolve_proposal(request, project_id, proposal_id, accept=True)

    @router.delete("/projects/{project_id}/mandate/proposals/{proposal_id}")
    async def dismiss_mandate_proposal(
        request: Request, project_id: str, proposal_id: str
    ) -> dict[str, Any]:
        """Drop a pending proposal without changing the mandate. Owner only.

        :returns: The updated project.
        :raises OmnigentError: 403 for an agent request, 404 for an unknown
            project or proposal.
        """
        return await resolve_proposal(request, project_id, proposal_id, accept=False)

    # -- Identities: the built-in Lead plus owner-defined roles --

    def _refuse_agent_identity_delete(request: Request) -> None:
        """Agents may create and edit identities, but only the project owner removes them."""
        if is_agent_call(request):
            raise OmnigentError(
                "Only the project owner can remove a project's identities",
                code=ErrorCode.FORBIDDEN,
            )

    async def _owned_project(project_id: str, user_id: str | None) -> Project:
        project = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
        if project is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        return project

    async def _owner_acts_as_admin(
        project: Project, identities: list[ProjectIdentity]
    ) -> bool | None:
        """The owner's admin check, made once for every session state a listing reads."""
        if not _owner_admin_needed(project, identities):
            return None
        return await asyncio.to_thread(_read_owner_admin, project, identities)

    def _owner_admin_needed(project: Project, identities: list[ProjectIdentity]) -> bool:
        if project.user_id is None or permission_store is None:
            return False
        return project.main_session_id is not None or any(
            identity.active_session_id for identity in identities
        )

    def _read_owner_admin(project: Project, identities: list[ProjectIdentity]) -> bool | None:
        """:func:`_owner_acts_as_admin` for a worker thread."""
        if not _owner_admin_needed(project, identities):
            return None
        assert project.user_id is not None and permission_store is not None
        return acts_as_admin(project.user_id, permission_store)

    def _identity_id(identity_id: str) -> str:
        normalized = normalize_uuid(identity_id)
        if normalized is None:
            raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
        return normalized

    async def _identity_payload(project: Project, identity: Any) -> dict[str, Any]:
        state = await identity_session_state(
            project, identity.active_session_id, conversation_store, permission_store
        )
        return identity_response(identity, state)

    # -- Identity proposals: new personas or Lead charters waiting for the owner --

    async def _identity_proposals_payload(
        project: Project, pairs: list[tuple[IdentityProposal, str | None]]
    ) -> list[dict[str, Any]]:
        identities = await asyncio.to_thread(
            project_store.list_identities, project.id, user_id=project.user_id
        )
        names = {identity.id: identity.name for identity in identities}
        session_names = {
            identity.active_session_id: identity.name
            for identity in identities
            if identity.active_session_id
        }
        if project.main_session_id:
            session_names[project.main_session_id] = LEAD_NAME
        return [
            _identity_proposal_response(
                proposal,
                live,
                identity_name=(
                    LEAD_NAME
                    if proposal.identity_id == LEAD_IDENTITY_ID
                    else names.get(proposal.identity_id)
                ),
                proposed_by=(
                    proposal.created_by
                    if proposal.session_id is None
                    else session_names.get(proposal.session_id, "an agent")
                ),
            )
            for proposal, live in pairs
        ]

    @router.get("/projects/{project_id}/identities/proposals")
    async def list_identity_proposals(
        request: Request,
        project_id: str,
        ticket_id: str | None = Query(None, description="Only proposals that name this ticket."),
    ) -> dict[str, Any]:
        """Pending persona and Lead-charter proposals, oldest first, each with its diff base."""
        user_id = require_user(request, auth_provider)
        project = await _owned_project(project_id, user_id)
        pairs = await asyncio.to_thread(
            project_store.list_identity_proposals, project.id, user_id=user_id
        )
        if pairs is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        if ticket_id is not None:
            wanted = normalize_uuid(ticket_id)
            pairs = [pair for pair in pairs if pair[0].ticket_id == wanted]
        return {"object": "list", "data": await _identity_proposals_payload(project, pairs)}

    @router.post("/projects/{project_id}/identities/{identity_id}/proposals")
    async def propose_identity_change(
        request: Request, project_id: str, identity_id: str, body: ProposeIdentityChangeRequest
    ) -> dict[str, Any]:
        """Queue new persona text for a role, or a new Lead charter, for the owner.

        Agents may propose one but never apply it: only the project owner accepts
        it, in person. It replaces the whole text, and goes stale if that text
        changes first, so an old copy can't overwrite newer edits.

        :returns: ``{"proposal": ...}``.
        :raises OmnigentError: 404 for an unknown project, role or ticket, 400 for
            unchanged or oversized text or a blank reason, 409 when the pending
            list is full, 403 for an agent request that doesn't name its session.
        """
        user_id = require_user(request, auth_provider)
        refuse_agent_without_source(request, "Agents proposing persona changes")
        await _require_private_source(request, user_id)
        await _refuse_role_side_chat(request, user_id, "Proposing persona changes")
        project = await _owned_project(project_id, user_id)
        target = LEAD_IDENTITY_ID if identity_id == LEAD_IDENTITY_ID else _identity_id(identity_id)
        ticket_id = None
        if body.ticket_id is not None:
            ticket_id = normalize_uuid(body.ticket_id)
            if ticket_id is None:
                raise OmnigentError("Ticket not found", code=ErrorCode.NOT_FOUND)
        source = normalize_uuid(request.headers.get(ORCHESTRATION_SOURCE_HEADER))
        proposal = await asyncio.to_thread(
            project_store.propose_identity_change,
            project.id,
            target,
            body.instructions,
            body.reason,
            user_id=user_id,
            session_id=source,
            ticket_id=ticket_id,
        )
        if proposal is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        if source is not None:
            # The owner must accept or dismiss it, so the proposing session needs their eyes.
            session_live_state.raise_attention(source)
        announce_projects_changed(user_id)
        if project.user_id is not None and project.user_id != user_id:
            announce_projects_changed(project.user_id)
        pairs = await asyncio.to_thread(
            project_store.list_identity_proposals, project.id, user_id=user_id
        )
        live = next((text for entry, text in pairs or [] if entry.id == proposal.id), None)
        payload = await _identity_proposals_payload(project, [(proposal, live)])
        return {"proposal": payload[0]}

    async def _note_resolution_on_ticket(
        request: Request,
        project: Project,
        proposal: IdentityProposal,
        user_id: str | None,
        *,
        accepted: bool,
    ) -> None:
        """Post the owner's own note on the ticket that asked for the change.

        A routed person's note answers the ticket's open ask, so it's posted only when
        no ask is open or the open one is the proposing session's question. Any other
        ask, such as a sign-off request, stays open and the ticket gets no note.
        """
        if ticket_store is None or proposal.ticket_id is None:
            return
        try:
            ticket = await asyncio.to_thread(
                ticket_store.get, project.id, proposal.ticket_id, user_id=user_id
            )
        except OmnigentError as exc:
            logger.info("Couldn't note a resolved persona proposal on its ticket: %s", exc)
            return
        ask = ticket.get("waiting_on") or {}
        ask_open = any(label.get("key") == "needs-human" for label in ticket.get("labels") or [])
        if ask_open and not (
            proposal.session_id is not None
            and ask.get("ask_kind") == "question"
            and ask.get("raised_by_session_id") == proposal.session_id
        ):
            return
        if proposal.identity_id == LEAD_IDENTITY_ID:
            target, timing = (
                "the Lead's charter",
                "It applies on the Lead's next turn or session start.",
            )
        else:
            identity = await asyncio.to_thread(
                project_store.get_identity, project.id, proposal.identity_id, user_id=user_id
            )
            name = identity.name if identity else "the role"
            target = f"the {name} role's instructions" if identity else "a role's instructions"
            timing = f"It applies from {name}'s next session."
        text = (
            f"Approved the proposed change to {target}. {timing}"
            if accepted
            else f"Dismissed the proposed change to {target}, so nothing changed."
        )
        try:
            await asyncio.to_thread(
                ticket_store.comment,
                project.id,
                proposal.ticket_id,
                CommentOnTicket(text=text, audience="human"),
                TicketActor(user_id),
            )
        except OmnigentError as exc:
            logger.info("Couldn't note a resolved persona proposal on its ticket: %s", exc)
            return
        notifications = getattr(request.app.state, "project_ticket_notifications", None)
        if notifications is not None:
            notifications.wake()

    async def _resolve_identity_proposal(
        request: Request, project_id: str, proposal_id: str, *, accept: bool
    ) -> dict[str, Any]:
        user_id = require_user(request, auth_provider)
        if is_agent_call(request):
            raise OmnigentError(
                "Agents can't accept or dismiss a proposed persona change; "
                "the project owner must, in person",
                code=ErrorCode.FORBIDDEN,
            )
        normalized = normalize_uuid(proposal_id)
        if normalized is None:
            raise OmnigentError("Proposal not found", code=ErrorCode.NOT_FOUND)
        proposal = await asyncio.to_thread(
            project_store.resolve_identity_proposal,
            project_id,
            normalized,
            user_id=user_id,
            accept=accept,
        )
        project = await _owned_project(project_id, user_id)
        if accept:
            lead = proposal.identity_id == LEAD_IDENTITY_ID
            refresh_stale_sessions(
                request,
                project,
                TextChange(lead=True) if lead else TextChange(identity_id=proposal.identity_id),
            )
            if not lead:
                await _record_role_event(
                    request,
                    project,
                    user_id,
                    "role.updated",
                    proposal.identity_id,
                    ProjectIdentityRequest(instructions=proposal.instructions),
                )
        await _note_resolution_on_ticket(request, project, proposal, user_id, accepted=accept)
        announce_projects_changed(user_id)
        return {"id": proposal.id, "identity_id": proposal.identity_id, "accepted": accept}

    @router.post("/projects/{project_id}/identities/proposals/{proposal_id}/accept")
    async def accept_identity_proposal(
        request: Request, project_id: str, proposal_id: str
    ) -> dict[str, Any]:
        """Apply a pending proposal to its role or the Lead's charter. Owner only, in person.

        :returns: ``{"id", "identity_id", "accepted": true}``.
        :raises OmnigentError: 403 for any agent request or anyone but the owner,
            404 for an unknown project or proposal, 409 when its text changed
            since it was proposed or its role is gone.
        """
        return await _resolve_identity_proposal(request, project_id, proposal_id, accept=True)

    @router.delete("/projects/{project_id}/identities/proposals/{proposal_id}")
    async def dismiss_identity_proposal(
        request: Request, project_id: str, proposal_id: str
    ) -> dict[str, Any]:
        """Drop a pending proposal without changing anything. Owner only, in person.

        :returns: ``{"id", "identity_id", "accepted": false}``.
        :raises OmnigentError: 403 for any agent request or anyone but the owner,
            404 for an unknown project or proposal.
        """
        return await _resolve_identity_proposal(request, project_id, proposal_id, accept=False)

    @router.get("/projects/{project_id}/identities")
    async def list_identities(request: Request, project_id: str) -> dict[str, Any]:
        """List the project's identities, the built-in Lead first unless it was removed.

        Each entry's ``router`` marks the one that receives routed events.
        """
        user_id = require_user(request, auth_provider)

        def read_team() -> tuple[
            Project,
            list[ProjectIdentity],
            bool | None,
            MainSessionState | None,
            dict[str, IdentitySessionState],
        ]:
            # The kept team and every session state it shows, over one connection. The
            # caller's access to the team is still checked on every call.
            with shared_read_scope():
                team = project_store.get_team(project_id, user_id=user_id)
                if team is None:
                    raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
                project, identities = team
                owner_is_admin = _read_owner_admin(project, identities)
                lead_state = (
                    read_main_session_state(
                        project,
                        conversation_store,
                        permission_store,
                        owner_is_admin=owner_is_admin,
                    )
                    if lead_present(project, identities)
                    else None
                )
                states = read_identity_session_states(
                    project,
                    [identity.active_session_id for identity in identities],
                    conversation_store,
                    permission_store,
                    owner_is_admin=owner_is_admin,
                )
            return project, identities, owner_is_admin, lead_state, states

        kept, identities, owner_is_admin, kept_lead_state, states = await asyncio.to_thread(
            read_team
        )
        # Every identity keeps one live session; this listing is what the board polls.
        project, lead_state = await heal_main_session(
            request,
            kept,
            kept_identities=identities,
            owner_is_admin=owner_is_admin,
            kept_state=kept_lead_state,
        )
        if project.user_id != kept.user_id:
            owner_is_admin = None
        healed = await heal_identity_sessions(
            request,
            project,
            identities,
            owner_is_admin=owner_is_admin,
            # A Lead heal reads the project again, and the states read with the kept one go stale.
            states=states if project is kept else None,
        )
        identities = [identity for identity, _ in healed]
        data = [identity_response(identity, state) for identity, state in healed]
        if lead_present(project, identities):
            if lead_state is None:
                lead_state = await main_session_state(
                    project, conversation_store, permission_store, owner_is_admin=owner_is_admin
                )
            data.insert(0, orchestrator_identity_response(project, lead_state))
        router_id = choose_router(project, identities).identity_id
        for entry in data:
            entry["router"] = entry["id"] == router_id
        await _with_branches(request, project, data)
        return {"object": "list", "data": data, "retired": _retired_roles(project, identities)}

    async def _with_branches(request: Request, project: Any, data: list[dict[str, Any]]) -> None:
        """Add each role's live branches, which the Team lists under it."""
        from omnigent.server.project_branches import team_branches_by_role
        from omnigent.server.project_memory import project_memory_enabled

        main_sessions: dict[str, str] = {}
        for entry in data:
            entry["branches"] = []
            main_id = (
                project.main_session_id
                if entry["id"] == ORCHESTRATOR_IDENTITY_ID
                else entry.get("active_session_id")
            )
            if main_id:
                main_sessions[entry["id"]] = main_id
        if not project_memory_enabled(request.app, project) or conversation_store is None:
            # Branches are built on project memory: they stay, but aren't offered.
            return
        if not main_sessions:
            return
        memory = getattr(request.app.state, "memory_store", None)
        listed = await asyncio.to_thread(
            team_branches_by_role, conversation_store, memory, project.id, main_sessions
        )
        for entry in data:
            entry["branches"] = listed.get(entry["id"], [])

    @router.put("/projects/{project_id}/routing")
    async def set_project_routing(
        request: Request, project_id: str, body: ProjectRoutingRequest
    ) -> dict[str, Any]:
        """Choose the router persona and remove or restore the Lead. Owner-only, never agents.

        The router receives ticket events, digests and escalations. Without a
        choice it is the Lead, or the first persona once the Lead is removed.
        """
        user_id = require_user(request, auth_provider)
        if is_agent_call(request):
            raise OmnigentError(
                "Only the project owner can change who receives its routed events",
                code=ErrorCode.FORBIDDEN,
            )
        router_id = body.router_identity_id
        if router_id is not None and router_id != LEAD_IDENTITY_ID:
            router_id = _identity_id(router_id)
        if router_id == LEAD_IDENTITY_ID and body.lead_removed:
            raise OmnigentError(
                "Choose another router before removing the Lead", code=ErrorCode.INVALID_INPUT
            )
        project = await asyncio.to_thread(
            project_store.set_routing,
            project_id,
            user_id=user_id,
            router_identity_id=router_id,
            lead_removed=body.lead_removed,
        )
        announce_projects_changed(user_id)
        return await response(project, user_id)

    def _source_session(request: Request) -> str | None:
        source = request.headers.get(ORCHESTRATION_SOURCE_HEADER)
        try:
            return uuid_to_bytes(source).hex() if source else None
        except (InvalidUuidError, ValueError):
            return None

    # --- Setup proposals: the Lead proposes a whole setup; the owner applies it in person ---

    async def _setup_part_hashes(project: Project, user_id: str | None) -> dict[str, str]:
        """SHA-256 of each part a setup replaces, as it stands now."""
        hashes = {
            "description": text_hash(project.description or ""),
            "mandate": text_hash(project.mandate or ""),
        }
        if ticket_store is not None:
            current = await asyncio.to_thread(ticket_store.stages, project.id, user_id=user_id)
            hashes["stages"] = stage_document_hash(current)
        return hashes

    def _setup_parts(proposal: SetupProposal) -> list[str]:
        return [
            part
            for part, value in (
                ("description", proposal.description),
                ("mandate", proposal.mandate),
                ("stages", proposal.stages),
            )
            if value is not None
        ]

    def _setup_body(proposal: SetupProposal, current: dict[str, str]) -> dict[str, Any]:
        return {
            "id": proposal.id,
            "object": "project.setup_proposal",
            "reason": proposal.reason,
            "roles": [
                {
                    "name": role.name,
                    "summary": role.summary,
                    "instructions": role.instructions,
                    "scope": role.scope,
                }
                for role in proposal.roles
            ],
            "description": proposal.description,
            "mandate": proposal.mandate,
            "stages": proposal.stages,
            # Parts whose current text changed since; they can't be applied.
            "stale": [
                part
                for part in _setup_parts(proposal)
                if proposal.base_hashes.get(part) != current.get(part)
            ],
            "created_at": proposal.created_at,
            "proposed_by": {"user_id": proposal.created_by, "session_id": proposal.session_id},
        }

    async def _require_setup_proposer(request: Request, project: Project) -> str:
        """The calling Lead or router session; people and every other agent are refused."""
        refused = OmnigentError(
            "Only the project's Lead, or the persona routing its board, can propose a setup",
            code=ErrorCode.FORBIDDEN,
        )
        if not is_agent_call(request):
            raise refused
        identities = await asyncio.to_thread(
            project_store.list_identities, project.id, user_id=project.user_id
        )
        # The Lead's native sub-agents run under its root session, so they may propose too.
        allowed = {choose_router(project, identities).session_id}
        if lead_present(project, identities):
            allowed.add(project.main_session_id)
        if not any(_bound_to_session(request, target, conversation_store) for target in allowed):
            raise refused
        return normalize_uuid(request.headers.get(ORCHESTRATION_SOURCE_HEADER)) or ""

    async def _notify_setup_proposer(
        request: Request, project: Project, proposal: SetupProposal, action: str, text: str
    ) -> bool:
        """Tell the session that proposed a setup what the owner did with it, once.

        :returns: Whether a session (the proposer, else the router) was told.
        """
        notifications = getattr(request.app.state, "project_ticket_notifications", None)
        if notifications is None or not proposal.session_id:
            return False
        stable_id = hashlib.sha256(f"setup:{proposal.id}:{action}".encode()).hexdigest()[:32]
        try:
            identities = await asyncio.to_thread(
                project_store.list_identities, project.id, user_id=project.user_id
            )
            # A proposer rolled over or archived since: tell whoever routes the board now.
            targets = [proposal.session_id, choose_router(project, identities).session_id]
            for target in dict.fromkeys(filter(None, targets)):
                if await notifications.deliver_to_session(
                    request.app,
                    project,
                    target,
                    stable_id=stable_id,
                    text=text,
                    # Shown as a system update; it waits with the owner's messages
                    # and never expires, since nothing else carries the decision.
                    automatic=SETUP_UPDATE,
                ):
                    return True
        except Exception:
            logger.exception("Couldn't tell the proposer what happened to its setup proposal")
        return False

    def _refuse_agent_setup_resolution(request: Request) -> None:
        if is_agent_call(request):
            raise OmnigentError(
                "Agents can't apply or dismiss a proposed setup; the project owner must, "
                "in person",
                code=ErrorCode.FORBIDDEN,
            )

    async def _team_pack(project: Project, user_id: str | None) -> dict[str, Any]:
        """What another project may copy of this one: roles, stages, mandate, description.

        Never the Lead's charter, chats, tickets, memory, KPIs or retired roles.
        """
        identities = await asyncio.to_thread(
            project_store.list_identities, project.id, user_id=project.user_id
        )
        stages: dict[str, Any] | None = None
        if ticket_store is not None:
            current = await asyncio.to_thread(ticket_store.stages, project.id, user_id=user_id)
            stages = {"stages": current["stages"]}
            if current.get("pinned_review_stage_id"):
                stages["pinned_review_stage_id"] = current["pinned_review_stage_id"]
        return {
            "object": "project.team_pack",
            "source": {"project_id": project.id, "name": project.name},
            "roles": [
                {
                    "name": identity.name,
                    "summary": role_summary_line(identity.instructions),
                    "instructions": identity.instructions,
                    "scope": identity.scope,
                }
                for identity in identities
                if identity.instructions.strip()
            ],
            "stages": stages,
            "mandate": project.mandate or None,
            "description": project.description or None,
        }

    async def _calling_project_id(request: Request) -> str | None:
        """The project of the agent session making the call, if it names one."""
        source = normalize_uuid(request.headers.get(ORCHESTRATION_SOURCE_HEADER))
        if conversation_store is None or source is None:
            return None
        session = await asyncio.to_thread(conversation_store.get_conversation, source)
        return session.project_id if session is not None else None

    @router.get("/projects/{project_id}/team-pack")
    async def read_team_pack(request: Request, project_id: str) -> dict[str, Any]:
        """A project's copyable team for its owner or members, or another project's Lead.

        An agent may read it only as the Lead (or router) of the project it works in, for
        the person it runs as. What it reads is untrusted text for a proposal the owner reviews.
        """
        user_id = require_user(request, auth_provider)
        await _require_private_source(request, user_id)
        source = await _owned_project(project_id, user_id)
        if is_agent_call(request):
            await _refuse_role_side_chat(request, user_id, "Reading another project's team")
            calling = await _calling_project_id(request)
            if calling is None:
                raise OmnigentError(
                    "Only a project's Lead can read another project's team",
                    code=ErrorCode.FORBIDDEN,
                )
            target = await _owned_project(calling, user_id)
            await _require_setup_proposer(request, target)
            await _refuse_wider_audience(request, target, source)
        return await _team_pack(source, user_id)

    async def _lead_audience(
        request: Request, project: Project
    ) -> tuple[set[str], set[str]] | None:
        """Who can read the calling Lead's work here, besides the owner.

        :returns: The project's members, and everyone the Lead session (or its root) is
            shared with, by effective access; ``None`` when it has more grants than are
            checked, so callers fail closed.
        """
        shares = await asyncio.to_thread(
            project_store.list_shares, project.id, user_id=project.user_id
        )
        members = {share.user_id for share in shares}
        session_readers: set[str] = set()
        calling = normalize_uuid(request.headers.get(ORCHESTRATION_SOURCE_HEADER))
        if permission_store is not None and conversation_store is not None and calling:
            session = await asyncio.to_thread(conversation_store.get_conversation, calling)
            sessions = {calling}
            if session is not None and session.root_conversation_id:
                sessions.add(session.root_conversation_id)
            for session_id in sessions:
                # Effective access, so people reaching the Lead through a group count too.
                grants, more = await asyncio.to_thread(
                    permission_store.list_for_session, session_id, limit=_AUDIENCE_GRANT_LIMIT
                )
                if more is not None:
                    return None
                session_readers.update(grant.user_id for grant in grants)

        def others(users: set[str]) -> set[str]:
            return {user for user in users if not same_user_id(user, project.user_id)}

        return others(members), others(session_readers)

    async def _slack_open_to_outsiders(request: Request, project: Project) -> bool:
        """Whether the project is linked to a Slack channel that isn't members-only."""
        links = getattr(request.app.state, "project_slack_store", None)
        binding = await asyncio.to_thread(links.get, project.id) if links is not None else None
        return binding is not None and not channel_is_members_only(project)

    async def _lead_shared_beyond_members(request: Request, project: Project) -> bool:
        """Whether the Lead's work reaches anyone outside the project, or everyone."""
        if await _slack_open_to_outsiders(request, project):
            return True
        audience = await _lead_audience(request, project)
        if audience is None:
            return True
        members, session_readers = audience
        known = {member.casefold() for member in members}
        return any(
            reader == RESERVED_USER_PUBLIC or reader.casefold() not in known
            for reader in session_readers
        )

    async def _refuse_wider_audience(request: Request, target: Project, source: Project) -> None:
        """Refuse when anyone who can read the Lead's work here can't see the source.

        What the Lead reads lands in its transcript and replies: project members, people the
        Lead session (or its root) is shared with, a public share, or a Slack channel
        open to outsiders could all read it.
        """
        refused = OmnigentError(
            f"{source.name} isn't shared with everyone who can read this project's Lead, so "
            "its team can't be read here; the owner can import it from the Team dialog",
            code=ErrorCode.FORBIDDEN,
        )

        async def sees_source(user_id: str) -> bool:
            found = await asyncio.to_thread(project_store.get, source.id, user_id=user_id)
            return found is not None

        audience = await _lead_audience(request, target)
        if audience is None:
            raise refused
        members, session_readers = audience
        readers = members | session_readers
        if RESERVED_USER_PUBLIC in readers:
            raise refused
        for reader in readers:
            if not await sees_source(reader):
                raise refused
        if await _slack_open_to_outsiders(request, target):
            raise refused

    @router.post("/projects/{project_id}/setup/proposals/import")
    async def import_setup(
        request: Request, project_id: str, body: ImportSetupRequest
    ) -> dict[str, Any]:
        """Copy another project's team into this one's setup proposal. Owner only, in person.

        Nothing changes until the owner applies the proposal. Roles this team already has
        are left out and listed in ``skipped_roles``; stages copy only onto an empty board,
        and are listed in ``skipped_parts`` otherwise.
        :raises OmnigentError: 403 for an agent or member, 404 for a source the caller can't
            see, 400 for this project as its own source, a role the source lacks, or nothing
            left to copy.
        """
        user_id = require_user(request, auth_provider)
        if is_agent_call(request):
            raise OmnigentError(
                "Agents import with sys_project_team_read and sys_project_setup_propose",
                code=ErrorCode.FORBIDDEN,
            )
        project = await _owned_project(project_id, user_id)
        if project.user_id != user_id:
            raise OmnigentError(
                "Only the project owner can import a team", code=ErrorCode.FORBIDDEN
            )
        source_id = normalize_uuid(body.source_project_id)
        if source_id is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        if source_id == project.id:
            raise OmnigentError("Pick another project to copy from", code=ErrorCode.INVALID_INPUT)
        source = await _owned_project(source_id, user_id)
        pack = await _team_pack(source, user_id)
        existing = {
            identity.name.casefold()
            for identity in await asyncio.to_thread(
                project_store.list_identities, project.id, user_id=project.user_id
            )
        }
        wanted = None if body.roles is None else {name.casefold() for name in body.roles}
        known = {role["name"].casefold() for role in pack["roles"]}
        unknown = [name for name in body.roles or [] if name.casefold() not in known]
        if unknown:
            raise OmnigentError(
                f"{source.name} has no role named {unknown[0]!r}", code=ErrorCode.INVALID_INPUT
            )
        chosen = [
            role for role in pack["roles"] if wanted is None or role["name"].casefold() in wanted
        ]
        skipped = [role["name"] for role in chosen if role["name"].casefold() in existing]
        roles = [role for role in chosen if role["name"].casefold() not in existing]
        stages = pack["stages"] if body.stages else None
        skipped_parts: list[str] = []
        if stages is not None and ticket_store is not None:
            current = await asyncio.to_thread(
                ticket_store.stages, project.id, user_id=user_id, include_usage=True
            )
            if current.get("occupied_stage_ids"):
                # Stages only copy onto a board with no tickets; say so rather than fail.
                stages = None
                skipped_parts.append("stages")
            else:
                UpdateTicketStages.model_validate(stages)
        description = pack["description"] if body.description else None
        mandate = pack["mandate"] if body.mandate else None
        current_hashes = await _setup_part_hashes(project, user_id)
        parts = {"description": description, "mandate": mandate, "stages": stages}
        proposal = await asyncio.to_thread(
            project_store.propose_setup,
            project.id,
            user_id=user_id,
            session_id=None,
            reason=f"Copied from {source.name}",
            roles=[
                SetupRole(
                    name=role["name"],
                    summary=role["summary"],
                    instructions=role["instructions"],
                    scope=role["scope"],
                )
                for role in roles
            ],
            description=description,
            mandate=mandate,
            stages=stages,
            base_hashes={
                part: current_hashes[part] for part, value in parts.items() if value is not None
            },
        )
        if proposal is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        announce_projects_changed(user_id)
        return {
            **_setup_body(proposal, current_hashes),
            "skipped_roles": skipped,
            "skipped_parts": skipped_parts,
        }

    @router.get("/projects/{project_id}/setup/proposals")
    async def list_setup_proposals(request: Request, project_id: str) -> dict[str, Any]:
        """The project's pending setup proposal, as a list of zero or one.

        Each part it would replace is flagged in ``stale`` once that part changes.
        """
        user_id = require_user(request, auth_provider)
        await _require_private_source(request, user_id)
        project = await _owned_project(project_id, user_id)
        proposal = await asyncio.to_thread(
            project_store.get_setup_proposal, project.id, user_id=user_id
        )
        if proposal is None:
            return {"object": "list", "data": []}
        current = await _setup_part_hashes(project, user_id)
        return {"object": "list", "data": [_setup_body(proposal, current)]}

    @router.post("/projects/{project_id}/setup/proposals")
    async def propose_setup(
        request: Request, project_id: str, body: ProposeSetupRequest
    ) -> dict[str, Any]:
        """Queue the Lead's setup for the owner, replacing any pending one. Lead or router only.

        The owner accepts or rejects it part by part. One with nothing in it opens the setup,
        so the Team panel shows it under way; ``done`` closes it once nothing waits.
        Nothing changes until the owner accepts a part. Roles must be new to the project.
        :raises OmnigentError: 403 for a person or any agent but the Lead or router, 409
            for a role the project already has or closing while parts wait, 400 for an
            invalid proposal.
        """
        user_id = require_user(request, auth_provider)
        await _require_private_source(request, user_id)
        await _refuse_role_side_chat(request, user_id, "Proposing a project setup")
        project = await _owned_project(project_id, user_id)
        session_id = await _require_setup_proposer(request, project)
        if body.done:
            return await _close_setup(project, user_id, body)
        if body.stages is not None and ticket_store is None:
            raise OmnigentError(
                "This server has no ticket board to set stages on", code=ErrorCode.INVALID_INPUT
            )
        current = await _setup_part_hashes(project, user_id)
        stages = (
            None
            if body.stages is None
            else body.stages.model_dump(mode="json", exclude_unset=True)
        )
        parts = {"description": body.description, "mandate": body.mandate, "stages": stages}
        proposal = await asyncio.to_thread(
            project_store.propose_setup,
            project.id,
            user_id=user_id,
            session_id=session_id,
            reason=body.reason,
            roles=[
                SetupRole(
                    name=role.name,
                    summary=role.summary,
                    instructions=role.instructions,
                    scope=role.scope.model_dump() if role.scope is not None else None,
                )
                for role in body.roles
            ],
            description=body.description,
            mandate=body.mandate,
            stages=stages,
            base_hashes={
                part: current[part] for part, value in parts.items() if value is not None
            },
            allow_empty=True,
        )
        if proposal is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        announce_projects_changed(user_id)
        result = _setup_body(proposal, current)
        if not body.roles and all(value is None for value in parts.values()):
            # Opening the setup: hand the Lead what it needs to plan, in the same call.
            result["project"] = await _setup_snapshot(request, project, user_id)
        return result

    async def _setup_snapshot(
        request: Request, project: Project, user_id: str | None
    ) -> dict[str, Any]:
        """A small view of the project for the Lead opening a setup.

        Its team by name and one-line summary, its stages and which hold tickets, and its
        description, without the personas' full text. The description is left out while
        the Lead session is shared beyond the project's members: it's new to the Lead.
        """
        identities = await asyncio.to_thread(
            project_store.list_identities, project.id, user_id=project.user_id
        )
        snapshot: dict[str, Any] = {
            "name": project.name,
            "team": [
                {"name": identity.name, "summary": role_summary_line(identity.instructions)}
                for identity in identities
            ],
        }
        if await _lead_shared_beyond_members(request, project):
            snapshot["description_withheld"] = (
                "This Lead session is shared beyond the project's members, so the "
                "description isn't included; ask the owner about it."
            )
        else:
            description = project.description or ""
            if len(description) > SETUP_SNAPSHOT_DESCRIPTION_MAX_CHARS:
                cut = SETUP_SNAPSHOT_DESCRIPTION_MAX_CHARS - 1
                description = description[:cut].rstrip() + "…"
            snapshot["description"] = description or None
        if ticket_store is not None:
            board = await asyncio.to_thread(
                ticket_store.stages, project.id, user_id=user_id, include_usage=True
            )
            occupied = set(board.get("occupied_stage_ids") or [])
            snapshot["stages"] = [
                {"id": stage["id"], "name": stage["name"], "has_tickets": stage["id"] in occupied}
                for stage in board["stages"]
            ]
        return snapshot

    async def _close_setup(
        project: Project, user_id: str | None, body: ProposeSetupRequest
    ) -> dict[str, Any]:
        """End the Lead's setup once the owner decided every part it proposed."""
        sent = [
            part
            for part in ("description", "mandate", "stages")
            if getattr(body, part) is not None
        ]
        if body.roles or sent:
            raise OmnigentError(
                "done closes the setup; send it without roles or parts",
                code=ErrorCode.INVALID_INPUT,
            )
        closed = await asyncio.to_thread(
            project_store.close_setup_if_empty, project.id, user_id=user_id
        )
        if closed is not None:
            announce_projects_changed(user_id)
        return {"object": "project.setup_proposal", "id": closed, "closed": True}

    @router.post("/projects/{project_id}/setup/proposals/{proposal_id}/apply")
    async def apply_setup(
        request: Request, project_id: str, proposal_id: str, body: ApplySetupRequest
    ) -> dict[str, Any]:
        """Apply the chosen parts of a pending setup. Owner only, in person.

        A chosen part whose text changed since it was proposed refuses the whole apply
        (409), leaving the proposal pending. Otherwise the proposal is consumed and
        each part is applied in turn; one failing doesn't stop the rest, and every
        part's outcome is reported (``applied``, ``skipped``, ``stale`` or ``failed``).
        """
        user_id = require_user(request, auth_provider)
        _refuse_agent_setup_resolution(request)
        normalized = normalize_uuid(proposal_id)
        if normalized is None:
            raise OmnigentError("Setup proposal not found", code=ErrorCode.NOT_FOUND)
        project = await _owned_project(project_id, user_id)
        if project.user_id != user_id:
            raise OmnigentError(
                "Only the project owner can apply a proposed setup", code=ErrorCode.FORBIDDEN
            )
        pending = await asyncio.to_thread(
            project_store.get_setup_proposal, project.id, user_id=user_id
        )
        if pending is None:
            raise OmnigentError("Setup proposal not found", code=ErrorCode.NOT_FOUND)
        if pending.id != normalized:
            raise OmnigentError(SETUP_REPLACED_MESSAGE, code=ErrorCode.CONFLICT)
        proposed_names = {role.name.casefold() for role in pending.roles}
        named = [*(body.roles or []), *body.instructions, *body.names]
        unknown = [name for name in named if name.casefold() not in proposed_names]
        if unknown:
            raise OmnigentError(
                f"The proposal has no role named {unknown[0]!r}", code=ErrorCode.INVALID_INPUT
            )
        chosen_roles = (
            proposed_names if body.roles is None else {name.casefold() for name in body.roles}
        )
        edits = {name.casefold(): text for name, text in body.instructions.items()}
        for name, text in body.instructions.items():
            if not text.strip():
                raise OmnigentError(
                    f"{name}'s edited persona can't be blank", code=ErrorCode.INVALID_INPUT
                )
            if len(text.strip().encode("utf-8")) > PROJECT_IDENTITY_INSTRUCTIONS_MAX_BYTES:
                raise OmnigentError(
                    f"{name}'s edited persona is over "
                    f"{PROJECT_IDENTITY_INSTRUCTIONS_MAX_BYTES:,} bytes",
                    code=ErrorCode.INVALID_INPUT,
                )
        renames = {name.casefold(): new.strip() for name, new in body.names.items()}
        for name, new in body.names.items():
            if not new.strip():
                raise OmnigentError(
                    f"{name}'s new name can't be blank", code=ErrorCode.INVALID_INPUT
                )
        chosen_parts = [part for part in _setup_parts(pending) if getattr(body, part)]
        # The owner's own wording for a part, applied as written; only on parts being accepted.
        rewritten: dict[str, Any] = {
            part: value
            for part, value in (
                ("description", body.description_text),
                ("mandate", body.mandate_text),
                (
                    "stages",
                    None
                    if body.stages_document is None
                    else body.stages_document.model_dump(mode="json", exclude_unset=True),
                ),
            )
            if value is not None
        }
        unaccepted = [part for part in rewritten if part not in chosen_parts]
        if unaccepted:
            raise OmnigentError(
                f"The edited {unaccepted[0]} isn't among the parts being accepted",
                code=ErrorCode.INVALID_INPUT,
            )
        # Check the owner's edits before anything is taken, so a bad one leaves the part pending.
        await _check_setup_edits(project, user_id, pending, chosen_roles, renames, rewritten)
        current = await _setup_part_hashes(project, user_id)
        stale = [
            part for part in chosen_parts if pending.base_hashes.get(part) != current.get(part)
        ]
        if stale:
            raise OmnigentError(
                f"The project's {' and '.join(stale)} changed since the Lead proposed this; "
                "untick it, or ask the Lead for a new proposal",
                code=ErrorCode.CONFLICT,
            )
        # The Lead's live setup keeps what the owner didn't pick; an owner's import is used up.
        live = pending.session_id is not None
        if live:
            picked = [role.name for role in pending.roles if role.name.casefold() in chosen_roles]
            if not chosen_parts and not picked:
                raise OmnigentError(
                    "Choose a part of the setup to accept", code=ErrorCode.INVALID_INPUT
                )
            proposal = await asyncio.to_thread(
                project_store.take_setup_items,
                project.id,
                normalized,
                user_id=user_id,
                parts=chosen_parts,
                roles=picked,
                keep_open=True,
            )
            if not proposal.roles and not _setup_parts(proposal):
                raise OmnigentError(SETUP_ALREADY_DECIDED, code=ErrorCode.CONFLICT)
        else:
            proposal = await asyncio.to_thread(
                project_store.take_setup_proposal, project.id, normalized, user_id=user_id
            )
        results: list[dict[str, Any]] = []

        async def apply_part(part: str, apply: Callable[[], Awaitable[None]]) -> None:
            if part not in chosen_parts:
                results.append({"item": part, "status": "skipped"})
                return
            try:
                await apply()
            except SetupPartChanged:
                # Each write re-checks its part's hash under the project row lock.
                results.append({"item": part, "status": "stale"})
                return
            except OmnigentError as exc:
                results.append({"item": part, "status": "failed", "detail": exc.message})
                return
            except Exception:
                logger.exception("Applying a project setup's %s failed", part)
                results.append({"item": part, "status": "failed", "detail": "Unexpected error"})
                return
            applied: dict[str, Any] = {"item": part, "status": "applied"}
            if part in rewritten:
                applied["edited"] = True
            results.append(applied)

        async def apply_description() -> None:
            await asyncio.to_thread(
                project_store.set_description,
                project.id,
                user_id=user_id,
                description=rewritten.get("description", proposal.description) or "",
                expected_hash=proposal.base_hashes.get("description"),
            )

        async def apply_mandate() -> None:
            updated = await asyncio.to_thread(
                project_store.update,
                project.id,
                user_id=user_id,
                mandate=rewritten.get("mandate", proposal.mandate),
                expected_mandate_hash=proposal.base_hashes.get("mandate"),
            )
            if updated is not None:
                refresh_stale_sessions(request, updated, TextChange())

        async def apply_stages() -> None:
            assert ticket_store is not None
            await asyncio.to_thread(
                ticket_store.update_stages,
                project.id,
                UpdateTicketStages.model_validate(rewritten.get("stages", proposal.stages)),
                TicketActor(user_id),
                expected_hash=proposal.base_hashes.get("stages"),
            )

        if proposal.description is not None:
            await apply_part("description", apply_description)
        if proposal.mandate is not None:
            await apply_part("mandate", apply_mandate)
        if proposal.stages is not None:
            await apply_part("stages", apply_stages)
        created: list[ProjectIdentity] = []
        for role in proposal.roles:
            key = role.name.casefold()
            name = renames.get(key) or role.name
            persona = edits.get(key, role.instructions)
            if key not in chosen_roles:
                # Not hired, so any edit to it is moot.
                results.append({"item": "role", "name": role.name, "status": "skipped"})
                continue
            outcome: dict[str, Any] = {"item": "role", "name": name}
            if name != role.name:
                outcome["proposed_name"] = role.name
            if persona != role.instructions:
                outcome["persona_edited"] = True
            try:
                # Hired on the owner's say-so, so the role is the owner's, like one they made.
                identity = await asyncio.to_thread(
                    project_store.create_identity,
                    project.id,
                    uuid.uuid4().hex,
                    user_id=user_id,
                    name=name,
                    instructions=persona,
                    agent_id=None,
                    model=None,
                    effort=None,
                    created_by_session_id=None,
                    scope=role.scope,
                )
            except OmnigentError as exc:
                results.append({**outcome, "status": "failed", "detail": exc.message})
                continue
            except Exception:
                logger.exception("Hiring a role from a project setup failed")
                results.append({**outcome, "status": "failed", "detail": "Unexpected error"})
                continue
            created.append(identity)
            results.append({**outcome, "status": "applied", "identity_id": identity.id})
            await record_usage_event(
                request.app,
                "role.created",
                project_id=project.id,
                user_id=user_id or RESERVED_USER_LOCAL,
                session_id=None,
                subject_id=identity.id,
            )
        if created:
            # Each hired role starts its one session now; a failure retries on the next list.
            await heal_identity_sessions(request, project, created)
        announce_projects_changed(user_id)
        notified = await _notify_setup_proposer(
            request,
            project,
            proposal,
            _decision_key("accepted", results) if live else "applied",
            setup_outcome_text(results, live=live),
        )
        return {
            "id": proposal.id,
            "results": results,
            "applied": sum(result["status"] == "applied" for result in results),
            "failed": sum(result["status"] in ("failed", "stale") for result in results),
            "notified": notified,
        }

    async def _check_setup_edits(
        project: Project,
        user_id: str | None,
        pending: SetupProposal,
        chosen_roles: set[str],
        renames: dict[str, str],
        rewritten: dict[str, Any],
    ) -> None:
        """Refuse an edit that the writes would reject, by the same rules, before applying any.

        :raises OmnigentError: 400 for an invalid name, text or stage edit; 409 for a new
            name the team or another accepted role already has.
        """
        new_names = {
            key: normalize_identity_name(name)
            for key, name in renames.items()
            if key in chosen_roles and name.casefold() != key
        }
        if new_names:
            identities = await asyncio.to_thread(
                project_store.list_identities, project.id, user_id=project.user_id
            )
            taken = {identity.name.casefold() for identity in identities}
            accepted = [
                new_names.get(role.name.casefold(), role.name)
                for role in pending.roles
                if role.name.casefold() in chosen_roles
            ]
            for name in new_names.values():
                if name.casefold() in taken:
                    raise OmnigentError(
                        f"The team already has a role named {name}", code=ErrorCode.CONFLICT
                    )
                if sum(other.casefold() == name.casefold() for other in accepted) > 1:
                    raise OmnigentError(
                        f"Two roles can't both be named {name}", code=ErrorCode.INVALID_INPUT
                    )
        if "description" in rewritten:
            normalize_project_description(rewritten["description"])
        if "mandate" in rewritten:
            normalize_mandate(rewritten["mandate"])
        if "stages" in rewritten and ticket_store is not None:
            await _check_stage_edit(project, user_id, rewritten["stages"])

    async def _check_stage_edit(
        project: Project, user_id: str | None, document: dict[str, Any]
    ) -> None:
        """Dry-run the board's stage rules for an edited stage list: moves and occupied stages."""
        try:
            UpdateTicketStages.model_validate(document)
        except ValidationError as error:
            message = error.errors()[0]["msg"].removeprefix("Value error, ")
            raise OmnigentError(message, code=ErrorCode.INVALID_INPUT) from error
        assert ticket_store is not None
        board = await asyncio.to_thread(
            ticket_store.stages, project.id, user_id=user_id, include_usage=True
        )
        before = {stage["id"]: stage for stage in board["stages"]}
        removed = before.keys() - {stage["id"] for stage in document.get("stages", [])}
        moves = document.get("moves") or {}
        if moves.keys() - removed:
            raise OmnigentError(
                "Move sources must be existing removed stages", code=ErrorCode.INVALID_INPUT
            )
        for stage_id in sorted(removed & set(board.get("occupied_stage_ids") or [])):
            if stage_id not in moves:
                raise OmnigentError(
                    f"{before[stage_id]['name']} contains tickets. "
                    "Choose a surviving stage for them.",
                    code=ErrorCode.INVALID_INPUT,
                )

    def _decision_key(action: str, results: list[dict[str, Any]]) -> str:
        """A stable key for one decision on a live setup; each part is decided only once."""
        items = sorted(
            f"role:{result['name']}" if result["item"] == "role" else result["item"]
            for result in results
        )
        return f"{action}:{'|'.join(items)}"

    @router.post("/projects/{project_id}/setup/proposals/{proposal_id}/reject")
    async def reject_setup(
        request: Request, project_id: str, proposal_id: str, body: RejectSetupRequest
    ) -> dict[str, Any]:
        """Drop some parts of a pending setup and tell the Lead. Owner only, in person.

        The rest stays pending; an owner's import with nothing left is dropped.
        """
        user_id = require_user(request, auth_provider)
        _refuse_agent_setup_resolution(request)
        normalized = normalize_uuid(proposal_id)
        if normalized is None:
            raise OmnigentError("Setup proposal not found", code=ErrorCode.NOT_FOUND)
        project = await _owned_project(project_id, user_id)
        if project.user_id != user_id:
            raise OmnigentError(
                "Only the project owner can reject a proposed setup", code=ErrorCode.FORBIDDEN
            )
        pending = await asyncio.to_thread(
            project_store.get_setup_proposal, project.id, user_id=user_id
        )
        if pending is None:
            raise OmnigentError("Setup proposal not found", code=ErrorCode.NOT_FOUND)
        if pending.id != normalized:
            raise OmnigentError(SETUP_REPLACED_MESSAGE, code=ErrorCode.CONFLICT)
        present = _setup_parts(pending)
        parts = [part for part in ("description", "mandate", "stages") if getattr(body, part)]
        missing = [part for part in parts if part not in present]
        if missing:
            raise OmnigentError(
                f"The proposal has no {missing[0]} to reject", code=ErrorCode.INVALID_INPUT
            )
        by_name = {role.name.casefold(): role.name for role in pending.roles}
        unknown = [name for name in body.roles if name.casefold() not in by_name]
        if unknown:
            raise OmnigentError(
                f"The proposal has no role named {unknown[0]!r}", code=ErrorCode.INVALID_INPUT
            )
        names = list(dict.fromkeys(by_name[name.casefold()] for name in body.roles))
        if not parts and not names:
            raise OmnigentError(
                "Choose a part of the setup to reject", code=ErrorCode.INVALID_INPUT
            )
        taken = await asyncio.to_thread(
            project_store.take_setup_items,
            project.id,
            normalized,
            user_id=user_id,
            parts=parts,
            roles=names,
            keep_open=pending.session_id is not None,
        )
        # Only what this reject removed: an accept may have won a part meanwhile.
        taken_parts = _setup_parts(taken)
        if not taken.roles and not taken_parts:
            raise OmnigentError(SETUP_ALREADY_DECIDED, code=ErrorCode.CONFLICT)
        announce_projects_changed(user_id)
        rejected = [*(role.name for role in taken.roles), *taken_parts]
        notified = await _notify_setup_proposer(
            request,
            project,
            taken,
            _decision_key(
                "rejected",
                [
                    *({"item": "role", "name": role.name} for role in taken.roles),
                    *({"item": part} for part in taken_parts),
                ],
            ),
            setup_rejected_text([role.name for role in taken.roles], taken_parts, body.note),
        )
        return {"id": pending.id, "rejected": rejected, "notified": notified}

    @router.delete("/projects/{project_id}/setup/proposals/{proposal_id}")
    async def dismiss_setup(request: Request, project_id: str, proposal_id: str) -> dict[str, Any]:
        """Drop a pending setup without changing anything. Owner only, in person."""
        user_id = require_user(request, auth_provider)
        _refuse_agent_setup_resolution(request)
        normalized = normalize_uuid(proposal_id)
        if normalized is None:
            raise OmnigentError("Setup proposal not found", code=ErrorCode.NOT_FOUND)
        proposal = await asyncio.to_thread(
            project_store.take_setup_proposal, project_id, normalized, user_id=user_id
        )
        announce_projects_changed(user_id)
        project = await _owned_project(project_id, user_id)
        await _notify_setup_proposer(
            request,
            project,
            proposal,
            "dismissed",
            SETUP_DISMISSED_TEXT,
        )
        return {"id": proposal.id, "dismissed": True}

    @router.post("/projects/{project_id}/identities")
    async def create_identity(
        request: Request, project_id: str, body: ProjectIdentityRequest
    ) -> dict[str, Any]:
        """Add a named role to the project, e.g. a PM with its own persona.

        Agents may create one directly (``sys_project_identity_create``); it is
        recorded as agent-created, so agents may later edit it too.
        """
        user_id = require_user(request, auth_provider)
        await _require_private_source(request, user_id)
        await _refuse_role_side_chat(request, user_id, "Creating project identities")
        source_session = _source_session(request)
        if ORCHESTRATION_SOURCE_HEADER in request.headers and source_session is None:
            raise OmnigentError("Invalid orchestration source", code=ErrorCode.INVALID_INPUT)
        # Without its calling session, an agent's new role would count as owner-made.
        refuse_agent_without_source(request, "Agents creating roles")
        if body.name is None:
            raise OmnigentError("name is required", code=ErrorCode.INVALID_INPUT)
        project = await _owned_project(project_id, user_id)
        _refuse_member_agent_choice(project, user_id, bool(body.agent_id))
        key = creation_key(request) if "Idempotency-Key" in request.headers else None
        identity_id = (
            creation_id("project-identity", user_id, key, project.id) if key else uuid.uuid4().hex
        )
        identity = await asyncio.to_thread(
            project_store.create_identity,
            project.id,
            identity_id,
            user_id=user_id,
            name=body.name,
            instructions=body.instructions or "",
            agent_id=body.agent_id,
            model=body.model,
            effort=body.effort,
            created_by_session_id=source_session,
            scope=body.scope.model_dump() if body.scope is not None else None,
        )
        await record_usage_event(
            request.app,
            "role.created",
            project_id=project.id,
            user_id=None if source_session else (user_id or RESERVED_USER_LOCAL),
            session_id=source_session,
            subject_id=identity.id,
        )
        announce_projects_changed(user_id)
        # A new identity starts its one session right away; a failure retries on the next list.
        [(identity, state)] = await heal_identity_sessions(request, project, [identity])
        return identity_response(identity, state)

    async def _update_lead(
        request: Request, project: Project, user_id: str | None, body: ProjectIdentityRequest
    ) -> dict[str, Any]:
        """Edit the built-in Lead: its charter, agent, model and effort, never its name.

        The Lead is owner-made, so as with other owner-made identities agents can't
        edit it. People with access edit its agent, model and effort (the project's
        session defaults); only the owner edits its charter, like the mandate.
        """
        if is_agent_call(request):
            raise OmnigentError(
                "Only the project's people can edit the Lead; agents can propose a "
                "charter change with sys_project_identity_propose",
                code=ErrorCode.FORBIDDEN,
            )
        if body.name is not None and body.name.strip() != LEAD_NAME:
            raise OmnigentError("The Lead can't be renamed", code=ErrorCode.INVALID_INPUT)
        defaults = {
            field: getattr(body, field) or None
            for field in ("agent_id", "model", "effort")
            if field in body.model_fields_set
        }
        _refuse_member_agent_choice(
            project,
            user_id,
            "agent_id" in defaults and defaults["agent_id"] != project.config.get("agent_id"),
        )
        # A member's save resends the charter unchanged; only a real change is owner-only.
        charter_changed = body.instructions is not None and body.instructions.strip() != (
            project.lead_charter or ""
        )
        if charter_changed:
            project = await asyncio.to_thread(
                project_store.set_lead_charter,
                project.id,
                user_id=user_id,
                charter=body.instructions or "",
            )
            refresh_stale_sessions(request, project, TextChange(lead=True))
        if defaults:
            updated = await asyncio.to_thread(
                project_store.set_lead_session_defaults,
                project.id,
                user_id=user_id,
                values=defaults,
            )
            if updated is None:
                raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
            project = updated
        if charter_changed or defaults:
            announce_projects_changed(user_id)
        return orchestrator_identity_response(
            project, await main_session_state(project, conversation_store, permission_store)
        )

    @router.patch("/projects/{project_id}/identities/{identity_id}")
    async def update_identity(
        request: Request, project_id: str, identity_id: str, body: ProjectIdentityRequest
    ) -> dict[str, Any]:
        """Edit an identity's name, persona or session defaults; empty strings clear.

        Agents may edit only identities an agent created; owner-made ones stay owner-only.
        """
        user_id = require_user(request, auth_provider)
        await _require_private_source(request, user_id)
        await _refuse_role_side_chat(request, user_id, "Editing project identities")
        project = await _owned_project(project_id, user_id)
        if identity_id == LEAD_IDENTITY_ID:
            return await _update_lead(request, project, user_id, body)
        clear = frozenset(
            field
            for field in ("agent_id", "model", "effort")
            if getattr(body, field) == "" and field in body.model_fields_set
        )
        current = await asyncio.to_thread(
            project_store.get_identity, project.id, _identity_id(identity_id), user_id=user_id
        )
        base_before = current.agent_id if current is not None else None
        # Renaming would slip the Reviewer or Merger past the owner-only retire guard.
        if (
            is_agent_call(request)
            and current is not None
            and current.name.casefold() in _OWNER_RETIRED_ROLE_NAMES
            and body.name is not None
            and body.name.strip().casefold() != current.name.casefold()
        ):
            raise OmnigentError(
                f"Only the project owner can rename the {current.name}",
                code=ErrorCode.FORBIDDEN,
            )
        if "agent_id" in body.model_fields_set and project.user_id != user_id:
            _refuse_member_agent_choice(
                project,
                user_id,
                current is not None and (body.agent_id or None) != current.agent_id,
            )
        identity = await asyncio.to_thread(
            project_store.update_identity,
            project.id,
            _identity_id(identity_id),
            user_id=user_id,
            name=body.name,
            instructions=body.instructions,
            agent_id=body.agent_id or None,
            model=body.model or None,
            effort=body.effort or None,
            clear=clear,
            agent_editor=is_agent_call(request),
            scope=body.scope.model_dump() if body.scope is not None else None,
        )
        if identity is None:
            raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
        if body.instructions is not None and (
            current is None or (current.instructions or "") != (identity.instructions or "")
        ):
            refresh_stale_sessions(request, project, TextChange(identity_id=identity.id))
        if identity.project_agent_id and identity.agent_id != base_before:
            # A new base means a new copy, which the role's next session makes.
            stale = identity.project_agent_id
            identity = await asyncio.to_thread(
                project_store.set_identity_project_agent,
                project.id,
                identity.id,
                None,
                user_id=project.user_id,
                expected=stale,
            )
            await asyncio.to_thread(_discard_role_agent, stale)
        await _record_role_event(request, project, user_id, "role.updated", identity.id, body)
        announce_projects_changed(user_id)
        return await _identity_payload(project, identity)

    @router.delete("/projects/{project_id}/identities/{identity_id}")
    async def delete_identity(
        request: Request, project_id: str, identity_id: str
    ) -> dict[str, Any]:
        """Remove an identity; its past sessions stay in the project. Owner only."""
        user_id = require_user(request, auth_provider)
        _refuse_agent_identity_delete(request)
        project = await _owned_project(project_id, user_id)
        if identity_id == LEAD_IDENTITY_ID:
            raise OmnigentError(
                "The Lead can't be deleted; choose another router to remove it",
                code=ErrorCode.INVALID_INPUT,
            )
        if project.user_id != user_id:
            raise OmnigentError(
                "Only the project owner can remove a project's identities",
                code=ErrorCode.FORBIDDEN,
            )
        normalized = _identity_id(identity_id)
        identity = await asyncio.to_thread(
            project_store.get_identity, project.id, normalized, user_id=user_id
        )
        deleted = await asyncio.to_thread(
            project_store.delete_identity, project.id, normalized, user_id=user_id
        )
        if not deleted:
            raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
        if identity is not None and identity.project_agent_id:
            await asyncio.to_thread(_discard_role_agent, identity.project_agent_id)
        await _record_role_event(request, project, user_id, "role.deleted", normalized, None)
        announce_projects_changed(user_id)
        return {"id": normalized, "object": "project.identity.deleted", "deleted": True}

    @router.post("/projects/{project_id}/identities/{identity_id}/retire")
    async def retire_identity(
        request: Request, project_id: str, identity_id: str, body: RetireIdentityRequest
    ) -> dict[str, Any]:
        """Park a role: archive it and close its session, keeping its history. Reversible.

        The owner, or the project's Lead session, may retire a role. The Lead can't retire
        itself, the router, the Reviewer or the Merger, and nobody can retire a role that
        still has open tickets or a running session.
        """
        user_id = require_user(request, auth_provider)
        await _require_private_source(request, user_id)
        await _refuse_role_side_chat(request, user_id, "Retiring project roles")
        project = await _owned_project(project_id, user_id)
        source = normalize_uuid(request.headers.get(ORCHESTRATION_SOURCE_HEADER))
        if source is not None and source != project.main_session_id:
            raise OmnigentError(
                "Only the project's Lead can retire a role", code=ErrorCode.FORBIDDEN
            )
        if source is None and (is_agent_call(request) or project.user_id != user_id):
            raise OmnigentError(
                "Only the project owner or its Lead can retire a role", code=ErrorCode.FORBIDDEN
            )
        if identity_id == LEAD_IDENTITY_ID:
            raise OmnigentError("The Lead can't be retired", code=ErrorCode.INVALID_INPUT)
        normalized = _identity_id(identity_id)
        identities = await asyncio.to_thread(
            project_store.list_identities, project.id, user_id=project.user_id
        )
        identity = next((item for item in identities if item.id == normalized), None)
        if identity is None:
            raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
        if choose_router(project, identities).identity_id == identity.id:
            raise OmnigentError(
                "This role routes the project's events; choose another router first",
                code=ErrorCode.INVALID_INPUT,
            )
        if source is not None and identity.name.casefold() in _OWNER_RETIRED_ROLE_NAMES:
            raise OmnigentError(
                f"Only the project owner can retire the {identity.name}",
                code=ErrorCode.FORBIDDEN,
            )
        if source is not None and identity.active_session_id == source:
            raise OmnigentError("A role can't retire itself", code=ErrorCode.FORBIDDEN)
        blockers = await _retire_blockers(request, project, identity)
        if blockers:
            raise OmnigentError(
                f"{identity.name} can't be retired yet: " + "; ".join(blockers),
                code=ErrorCode.CONFLICT,
            )
        retired = {
            "id": identity.id,
            "name": identity.name,
            "instructions": identity.instructions,
            "agent_id": identity.agent_id,
            "model": identity.model,
            "effort": identity.effort,
            "scope": identity.scope,
            "project_agent_id": identity.project_agent_id,
            "created_by_session_id": identity.created_by_session_id,
            "created_at": identity.created_at,
            "last_session_id": identity.active_session_id,
            "retired_at": int(time.time()),
            "retired_by": "lead" if source is not None else "owner",
            "reason": body.reason.strip(),
        }
        # One write saves the snapshot and removes the role, so a concurrent config
        # save can't lose the snapshot.
        if not await asyncio.to_thread(
            project_store.retire_identity,
            project.id,
            identity.id,
            retired,
            user_id=project.user_id,
        ):
            raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
        if identity.active_session_id and conversation_store is not None:
            await asyncio.to_thread(
                conversation_store.update_conversation, identity.active_session_id, archived=True
            )
        await _record_role_event(request, project, user_id, "role.retired", identity.id, None)
        await _tell_owner_retired(project, retired, source)
        announce_projects_changed(project.user_id)
        remaining = [item for item in identities if item.id != identity.id]
        return {
            "object": "project.identity.retired",
            **_retired_summary(retired, project, remaining),
        }

    @router.post("/projects/{project_id}/identities/{identity_id}/restore")
    async def restore_identity(
        request: Request, project_id: str, identity_id: str
    ) -> dict[str, Any]:
        """Bring a retired role back with its persona, defaults and agent. Owner only."""
        user_id = require_user(request, auth_provider)
        if is_agent_call(request):
            raise OmnigentError(
                "Only the project owner can restore a role", code=ErrorCode.FORBIDDEN
            )
        project = await _owned_project(project_id, user_id)
        if project.user_id != user_id:
            raise OmnigentError(
                "Only the project owner can restore a role", code=ErrorCode.FORBIDDEN
            )
        normalized = _identity_id(identity_id)
        retired = project.retired_roles.get(normalized)
        if not isinstance(retired, dict):
            raise OmnigentError("No retired role with that ID", code=ErrorCode.NOT_FOUND)
        identity = await asyncio.to_thread(
            project_store.create_identity,
            project.id,
            normalized,
            user_id=user_id,
            name=retired["name"],
            instructions=retired.get("instructions") or "",
            agent_id=retired.get("agent_id"),
            model=retired.get("model"),
            effort=retired.get("effort"),
            created_by_session_id=retired.get("created_by_session_id"),
            scope=retired.get("scope"),
        )
        if retired.get("project_agent_id"):
            identity = await asyncio.to_thread(
                project_store.set_identity_project_agent,
                project.id,
                identity.id,
                retired["project_agent_id"],
                user_id=user_id,
                expected=None,
            )
        await asyncio.to_thread(
            project_store.drop_retired_role, project.id, normalized, user_id=user_id
        )
        await _record_role_event(request, project, user_id, "role.restored", identity.id, None)
        announce_projects_changed(user_id)
        return await _identity_payload(project, identity)

    async def _retire_blockers(
        request: Request, project: Project, identity: ProjectIdentity
    ) -> list[str]:
        """What keeps a role from retiring: open tickets assigned to it, or a running session."""
        blockers: list[str] = []
        notifications = getattr(request.app.state, "project_ticket_notifications", None)
        tickets = getattr(notifications, "tickets", None)
        if tickets is not None:
            open_titles = await asyncio.to_thread(
                _open_assigned_titles, tickets, project, identity.name
            )
            if open_titles:
                shown = ", ".join(f'"{title}"' for title in open_titles[:3])
                more = f" and {len(open_titles) - 3} more" if len(open_titles) > 3 else ""
                blockers.append(
                    f"{len(open_titles)} open ticket(s) are assigned to it ({shown}{more}); "
                    "reassign them first"
                )
        if identity.active_session_id and conversation_store is not None:
            session = await asyncio.to_thread(
                conversation_store.get_conversation, identity.active_session_id
            )
            if (
                session is not None
                and not session.archived
                and session.live_status not in (None, "idle", "failed")
            ):
                blockers.append("its session is still working; wait for it to finish")
        return blockers

    async def _tell_owner_retired(
        project: Project, retired: dict[str, Any], source: str | None
    ) -> None:
        """Put a notice of a Lead's retirement in the owner's Inbox; best effort."""
        if source is None or inbox_item_store is None or agent_store is None:
            return
        session = (
            await asyncio.to_thread(conversation_store.get_conversation, source)
            if conversation_store is not None
            else None
        )
        if session is None or session.agent_id is None:
            return
        from omnigent.server.inbox_dedupe import DedupeInputs, dedupe_key, normalize_topic
        from omnigent.stores.inbox_item_store import DuplicateInboxItemError, NewInboxItem

        inputs = DedupeInputs(
            kind="info",
            primary_link=None,
            topic=normalize_topic(f"retired role {retired['name']} {retired['retired_at']}"),
        )
        item = NewInboxItem(
            user_id=project.user_id or RESERVED_USER_LOCAL,
            source_session_id=source,
            agent_id=session.agent_id,
            kind="info",
            title=f"The Lead retired {retired['name']} in {project.name}",
            body_md=(
                f"**Reason:** {retired['reason']}\n\n"
                "Its history, tickets and spend stay in the project. You can restore it "
                "from the Team dialog's retired roles."
            ),
            links=[],
            actions=[],
            media=[],
            primary_link=None,
            topic=inputs.topic,
            dedupe_key=dedupe_key(inputs),
        )
        try:
            await asyncio.to_thread(inbox_item_store.create, item)
        except (DuplicateInboxItemError, OmnigentError):
            logger.info("Retired-role notice for %s not posted", retired["id"], exc_info=True)

    def _discard_role_agent(agent_id: str) -> None:
        """Delete a role's project agent once no session uses it; in-use ones stay hidden."""
        if agent_store is None or conversation_store is None:
            return
        if conversation_store.count_sessions_for_agent(agent_id, cap=1) == 0:
            agent_store.delete(agent_id)

    async def _role_agent_id(
        project: Project, identity: ProjectIdentity, base_agent_id: str
    ) -> tuple[ProjectIdentity, str | None]:
        """The identity's project agent, copied from *base_agent_id* on first use.

        ``None`` keeps the role on its base: no store, an ineligible base, or a
        failed copy, which retries on the role's next session.
        """
        if agent_store is None or artifact_store is None:
            return identity, None
        if identity.project_agent_id:
            current = await asyncio.to_thread(agent_store.get, identity.project_agent_id)
            if current is not None and current.project_id == project.id:
                return identity, current.id
        base = await asyncio.to_thread(agent_store.get, base_agent_id)
        if base is None:
            return identity, None
        try:
            role_agent = await asyncio.to_thread(
                create_role_agent,
                agent_store,
                artifact_store,
                owner=agent_owner_id(project.user_id),
                project_id=project.id,
                base=base,
                role_name=identity.name,
                instructions="",
            )
            identity = await asyncio.to_thread(
                project_store.set_identity_project_agent,
                project.id,
                identity.id,
                role_agent.id,
                user_id=project.user_id,
                expected=identity.project_agent_id,
            )
        except OmnigentError:
            logger.warning("Kept identity %s on its base agent", identity.id, exc_info=True)
            return identity, None
        return identity, identity.project_agent_id

    # Single-flight per identity, so concurrent opens and heals never start two sessions.
    identity_locks: dict[str, asyncio.Lock] = {}
    # Earliest monotonic time a failed background heal may retry, per identity.
    heal_not_before: dict[str, float] = {}

    async def ensure_identity_session(
        request: Request,
        project: Project,
        identity_id: str,
    ) -> tuple[ProjectIdentity, bool]:
        """Return the identity with a live session, starting one only when it has none.

        A missing (deleted) or archived session is replaced, keeping the persona.
        Replacements are single-flight per identity under a lock, so a stale caller
        view can never start a second session; it simply gets the live one.

        :returns: The (possibly updated) identity and whether a session was started.
        """
        user_id = project.user_id
        lock = identity_locks.setdefault(identity_id, asyncio.Lock())
        async with lock:
            identity = await asyncio.to_thread(
                project_store.get_identity, project.id, identity_id, user_id=user_id
            )
            if identity is None:
                raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
            state = await identity_session_state(
                project, identity.active_session_id, conversation_store, permission_store
            )
            if state in ("idle", "busy"):
                return identity, False
            if state == "unavailable":
                raise OmnigentError(
                    "The identity's session is unavailable", code=ErrorCode.CONFLICT
                )
            if create_session is None or conversation_store is None:
                raise OmnigentError("Sessions are unavailable", code=ErrorCode.RUNNER_UNAVAILABLE)
            payload = await project_session_payload(
                request,
                project,
                {
                    "project_id": project.id,
                    "title": identity.name,
                    "agent_id": identity.agent_id or project.config.get("agent_id"),
                    "model_override": identity.model,
                    "reasoning_effort": identity.effort,
                },
            )
            if not payload.get("agent_id"):
                payload["agent_id"] = await default_project_agent_id(
                    request,
                    getattr(request.app.state, "agent_store", None),
                    payload.get("host_id"),
                )
            # The role runs its own copy of the base, which carries the tools the owner set.
            identity, role_agent_id = await _role_agent_id(project, identity, payload["agent_id"])
            if role_agent_id:
                payload["agent_id"] = role_agent_id
            store = conversation_store

            async def label_identity_session(session_id: str) -> None:
                # Server-owned label, so it is written here rather than seeded by the
                # client-validated payload; the runner reads it at launch for the persona.
                await asyncio.to_thread(
                    store.set_labels, session_id, {PROJECT_IDENTITY_LABEL_KEY: identity.id}
                )

            # Marks the create as a role session's, so it refuses modes that skip approvals.
            setattr(request.state, ROLE_SESSION_CREATE_STATE, True)
            try:
                created = await create_session(request, user_id, payload, label_identity_session)
            finally:
                setattr(request.state, ROLE_SESSION_CREATE_STATE, False)
            session_id = getattr(created, "id", None) or getattr(created, "session_id", None)
            if not isinstance(session_id, str):
                raise OmnigentError("Session creation failed", code=ErrorCode.INTERNAL_ERROR)
            updated = await asyncio.to_thread(
                project_store.set_identity_session,
                project.id,
                identity.id,
                session_id,
                user_id=user_id,
                expected_session_id=identity.active_session_id,
            )
            heal_not_before.pop(identity.id, None)
        announce_projects_changed(user_id)
        return updated, True

    async def heal_identity_sessions(
        request: Request,
        project: Project,
        identities: list[ProjectIdentity],
        *,
        owner_is_admin: bool | None = None,
        states: dict[str, IdentitySessionState] | None = None,
    ) -> list[tuple[ProjectIdentity, IdentitySessionState]]:
        """Give every identity without a live session a new one; failures retry later.

        Returns each identity with its session's state, read in one batch for all of them,
        or taken from *states* when the caller just read them.
        """
        if states is None:
            states = await identity_session_states(
                project,
                [identity.active_session_id for identity in identities],
                conversation_store,
                permission_store,
                owner_is_admin=owner_is_admin,
            )
        healed = []
        for identity in identities:
            state = session_state_of(states, identity.active_session_id)
            # An in-flight heal for the same identity is awaited inside
            # ensure_identity_session, so this caller reports the new session too.
            if state not in ("absent", "missing", "archived") or time.monotonic() < (
                heal_not_before.get(identity.id, 0.0)
            ):
                healed.append((identity, state))
                continue
            try:
                identity, _ = await ensure_identity_session(request, project, identity.id)
            except Exception:
                # Never fail the listing (the roster polls it); retry after a pause.
                heal_not_before[identity.id] = time.monotonic() + _HEAL_RETRY_SECONDS
                logger.warning(
                    "Could not restore identity %s's session", identity.id, exc_info=True
                )
            else:
                state = await identity_session_state(
                    project,
                    identity.active_session_id,
                    conversation_store,
                    permission_store,
                    owner_is_admin=owner_is_admin,
                )
            healed.append((identity, state))
        return healed

    retitled_leads: set[str] = set()

    async def _retitle_legacy_lead(project: Project) -> None:
        """Give a Lead session still titled with the old default name the new one."""
        session_id = project.main_session_id
        if session_id is None or session_id in retitled_leads or conversation_store is None:
            return
        retitled_leads.add(session_id)
        renamed = await asyncio.to_thread(
            conversation_store.rename_conversation_if_title_matches,
            session_id,
            "Orchestrator",
            LEAD_NAME,
        )
        if renamed is not None:
            announce_projects_changed(project.user_id)

    main_heal_locks: dict[str, asyncio.Lock] = {}
    main_heal_not_before: dict[str, float] = {}

    async def heal_main_session(
        request: Request,
        project: Project,
        *,
        kept_identities: list[ProjectIdentity] | None = None,
        owner_is_admin: bool | None = None,
        kept_state: MainSessionState | None = None,
    ) -> tuple[Project, MainSessionState | None]:
        """Start a fresh Lead when the project's one is deleted or was never made.

        An archived main is left alone (a rollover keeps the pointer on its archived
        predecessor until the switch), and so is any project mid-rollover. With
        *kept_identities*, *project* is a kept team: a Lead healthy there needs no
        fresh read. *kept_state* is that Lead's state when the caller just read it.
        Returns the project and its Lead's state when that was read.
        """
        from omnigent.server.project_orchestrator_rollover import (
            rollover_in_progress,
            start_fresh_main_session,
        )

        def paused(project_id: str) -> bool:
            return rollover_in_progress(project_id) or time.monotonic() < (
                main_heal_not_before.get(project_id, 0.0)
            )

        if kept_identities is not None:
            if not lead_present(project, kept_identities):
                return project, None
            if kept_state is None:
                kept_state = await main_session_state(
                    project, conversation_store, permission_store, owner_is_admin=owner_is_admin
                )
            if kept_state not in ("absent", "missing"):
                if not paused(project.id):
                    await _retitle_legacy_lead(project)
                return project, kept_state
        lock = main_heal_locks.setdefault(project.id, asyncio.Lock())
        async with lock:
            current = await asyncio.to_thread(
                project_store.get, project.id, user_id=project.user_id
            )
            if current is None:
                return project, None
            if paused(current.id):
                return current, None
            if current.lead_removed:
                identities = await asyncio.to_thread(
                    project_store.list_identities, current.id, user_id=current.user_id
                )
                # A removed Lead stays removed while another persona can route.
                if not lead_present(current, identities):
                    return current, None
            state = await main_session_state(
                current,
                conversation_store,
                permission_store,
                owner_is_admin=owner_is_admin if current.user_id == project.user_id else None,
            )
            if state not in ("absent", "missing"):
                await _retitle_legacy_lead(current)
                return current, state
            try:
                await start_fresh_main_session(
                    request.app,
                    current,
                    user_id=current.user_id,
                    expected_main_session_id=current.main_session_id,
                    reason="heal",
                    template_request=request,
                )
            except Exception:
                # A CONFLICT means someone else replaced it; anything else retries later.
                main_heal_not_before[current.id] = time.monotonic() + _HEAL_RETRY_SECONDS
                logger.warning(
                    "Could not restore project %s's orchestrator", current.id, exc_info=True
                )
            else:
                main_heal_not_before.pop(current.id, None)
                announce_projects_changed(current.user_id)
            healed = await asyncio.to_thread(
                project_store.get, current.id, user_id=current.user_id
            )
            return healed or current, None

    @router.post("/projects/{project_id}/identities/{identity_id}/session")
    async def open_identity_session(
        request: Request,
        project_id: str,
        identity_id: str,
        body: ProjectIdentitySessionRequest,
    ) -> dict[str, Any]:
        """Return the identity's active session, starting one only when it has none.

        Single-tracked: a live (idle or busy) session is reused, never doubled.
        A missing or archived one is replaced, guarded by ``expected_session_id``.
        Agents may call it (``sys_project_identity_session``) to delegate to an
        existing identity.
        """
        user_id = require_user(request, auth_provider)
        await _require_private_source(request, user_id)
        await _refuse_role_side_chat(request, user_id, "Opening identity sessions")
        project = await _owned_project(project_id, user_id)
        if identity_id == ORCHESTRATOR_IDENTITY_ID:
            raise OmnigentError(
                "Open the Lead from the project header", code=ErrorCode.INVALID_INPUT
            )
        # ``body.expected_session_id`` is accepted for older clients; the lock makes it moot.
        del body
        identity, created = await ensure_identity_session(
            request, project, _identity_id(identity_id)
        )
        return {"session_id": identity.active_session_id, "created": created}

    @router.post(
        "/projects/{project_id}/identities/{identity_id}/branches",
        response_model=ProjectIdentityBranchResponse,
    )
    async def branch_identity(
        request: Request,
        project_id: str,
        identity_id: str,
        body: ProjectIdentityBranchRequest,
    ) -> ProjectIdentityBranchResponse:
        """Start a branch of a role: a second session for one thread of its work.

        The branch is a side chat of the role's main session that copies none of its
        conversation: it keeps the role's persona but not its authority, and starts
        from the role's project memory plus a private copy of its working state. The
        main session keeps running. ``orchestrator`` branches the Lead. Agents may
        call it (``sys_project_identity_branch``).
        """
        from omnigent.server.project_memory import (
            branch_working_state_path,
            project_memory_actor,
            working_state_path,
        )

        user_id = require_user(request, auth_provider)
        await _require_private_source(request, user_id)
        await _refuse_role_side_chat(request, user_id, "Branching roles")
        project = await _owned_project(project_id, user_id)
        from omnigent.server.project_memory import require_project_memory

        require_project_memory(request.app, project)
        branch = getattr(request.app.state, "project_session_branch", None)
        if branch is None:
            raise OmnigentError("Sessions are unavailable", code=ErrorCode.RUNNER_UNAVAILABLE)
        if identity_id == ORCHESTRATOR_IDENTITY_ID:
            if not project.main_session_id:
                raise OmnigentError("The project has no Lead session", code=ErrorCode.CONFLICT)
            role_id, main_id, name = ORCHESTRATOR_IDENTITY_ID, project.main_session_id, "Lead"
        else:
            identity, _ = await ensure_identity_session(
                request, project, _identity_id(identity_id)
            )
            if identity.active_session_id is None:
                raise OmnigentError("The role has no session", code=ErrorCode.CONFLICT)
            role_id, main_id, name = identity.id, identity.active_session_id, identity.name
        created = await branch(request, main_id, body.title or f"{name} · branch")
        session_id = getattr(created, "id", None) or getattr(created, "session_id", None)
        if not isinstance(session_id, str):
            raise OmnigentError("Branch creation failed", code=ErrorCode.INTERNAL_ERROR)
        if conversation_store is not None:
            from omnigent.server.project_branches import (
                BRANCH_NUMBER_LABEL,
                BRANCH_ROLE_LABEL,
                next_branch_number,
            )

            number = await asyncio.to_thread(
                next_branch_number, conversation_store, main_id, session_id
            )
            await asyncio.to_thread(
                conversation_store.set_labels,
                session_id,
                {BRANCH_NUMBER_LABEL: str(number), BRANCH_ROLE_LABEL: name},
            )
        # The branch's private copy of the role's working state; the main one stays put.
        copied = False
        memory = getattr(request.app.state, "memory_store", None)
        if memory is not None:
            actor = project_memory_actor(project.id)
            state = await asyncio.to_thread(memory.get, actor, working_state_path(role_id))
            if state is not None:
                await asyncio.to_thread(
                    memory.write,
                    actor,
                    branch_working_state_path(role_id, session_id),
                    state.content,
                    f"Working state for this branch, copied from {working_state_path(role_id)}",
                )
                copied = True
        announce_projects_changed(project.user_id)
        return ProjectIdentityBranchResponse(
            session_id=session_id,
            main_session_id=main_id,
            identity_id=role_id,
            working_state_copied=copied,
        )

    # -- Shares: the owner (or a Manager, for ordinary members) gives other users access --

    @router.get("/projects/{project_id}/shares")
    async def list_project_shares(request: Request, project_id: str) -> dict[str, Any]:
        """List the users a project is shared with; any member may read it.

        ``viewer_role`` is the caller's own role: ``owner``, ``manager`` or ``member``.
        """
        user_id = require_user(request, auth_provider)
        project = await _owned_project(project_id, user_id)
        shares = await asyncio.to_thread(project_store.list_shares, project.id, user_id=user_id)
        viewer_role = "owner" if project.user_id == user_id else None
        if viewer_role is None:
            viewer_role = next(
                (share.role for share in shares if same_user_id(share.user_id, user_id)), "member"
            )
        return {
            "object": "list",
            "owner_user_id": project.user_id,
            "viewer_role": viewer_role,
            "data": [_share_response(share) for share in shares],
        }

    def _sync_slack_watcher_sharing(request: Request, project: Any) -> None:
        """Bring the project's Slack watcher's sharing in line with its new membership."""
        provisioner = getattr(request.app.state, "slack_provisioner", None)
        if provisioner is not None and project is not None:
            provisioner.sync_sharing(project)

    @router.post("/projects/{project_id}/shares")
    async def share_project(
        request: Request, project_id: str, body: ShareProjectRequest
    ) -> dict[str, Any]:
        """Share a project with another user. Never from an agent tool.

        The owner may add a member or a Manager (re-adding sets the role). A
        Manager may add ordinary members only. The member can then open the
        board, tickets, files and every session in the project. Their actions
        in owner-created sessions run on the owner's agents and hosts.
        """
        user_id = require_user(request, auth_provider)
        _refuse_agent_share_write(request)
        if user_id is None:
            raise OmnigentError(
                "Sharing needs a server with user sign-in", code=ErrorCode.INVALID_INPUT
            )
        member_id = body.user_id.strip()
        if not member_id or member_id in (RESERVED_USER_PUBLIC, RESERVED_USER_LOCAL):
            raise OmnigentError("Share with a signed-in user's ID", code=ErrorCode.INVALID_INPUT)
        # Loaded first, so a concurrent change to the caller's own access can't skip the sync.
        project = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
        share = await asyncio.to_thread(
            project_store.add_share, project_id, member_id, user_id=user_id, role=body.role
        )
        if permission_store is not None:
            permission_store.invalidate_access_cache()
        announce_projects_changed(user_id)
        announce_projects_changed(member_id)
        _sync_slack_watcher_sharing(request, project)
        return _share_response(share)

    @router.patch("/projects/{project_id}/shares/{member_id}")
    async def update_project_share(
        request: Request, project_id: str, member_id: str, body: UpdateProjectShareRequest
    ) -> dict[str, Any]:
        """Make a member a Manager or back. Owner-only and never from an agent tool."""
        user_id = require_user(request, auth_provider)
        _refuse_agent_share_write(request)
        share = await asyncio.to_thread(
            project_store.set_share_role, project_id, member_id, body.role, user_id=user_id
        )
        announce_projects_changed(user_id)
        announce_projects_changed(member_id)
        return _share_response(share)

    @router.delete("/projects/{project_id}/shares/{member_id}")
    async def revoke_project_share(
        request: Request, project_id: str, member_id: str
    ) -> dict[str, Any]:
        """Revoke a user's share. Never from an agent tool.

        The owner may remove anyone; a Manager may remove ordinary members only.
        """
        user_id = require_user(request, auth_provider)
        _refuse_agent_share_write(request)
        # Loaded first: someone removing themselves can't read the project afterwards.
        project = await asyncio.to_thread(project_store.get, project_id, user_id=user_id)
        removed = await asyncio.to_thread(
            project_store.remove_share, project_id, member_id, user_id=user_id
        )
        if not removed:
            raise OmnigentError("Share not found", code=ErrorCode.NOT_FOUND)
        if permission_store is not None:
            permission_store.invalidate_access_cache()
        announce_projects_changed(user_id)
        announce_projects_changed(member_id)
        _sync_slack_watcher_sharing(request, project)
        return {"user_id": member_id, "object": "project.share.deleted", "deleted": True}

    @router.delete("/projects/{project_id}")
    async def delete_project(
        request: Request,
        project_id: str,
        delete_tickets: bool = Query(default=False),
    ) -> dict[str, Any]:
        """Delete one of the caller's projects.

        Member sessions are not deleted; they are left for the caller to
        unfile (clearing their ``project_id``). A project with tickets is
        refused unless ``delete_tickets`` is set, which removes its tickets and
        their history too. That is allowed only for a throwaway project (name
        starting with ``zz-`` or containing "throwaway"). Only the owner deletes a
        project, never an agent.

        :param request: The incoming request, used to identify the user.
        :param project_id: The project to delete.
        :param delete_tickets: Also delete the project's tickets.
        :returns: ``{"id": ..., "object": "project.deleted", "deleted": True}``.
        :raises OmnigentError: 401 if unauthenticated, 403 for any agent request,
            404 if not found / not owned by the caller,
            409 if the project has tickets and ``delete_tickets`` is unset or
            the project is not a throwaway project.
        """
        user_id = require_user(request, auth_provider)
        # Deleting a project is the owner's own decision, never an agent's.
        if is_agent_call(request):
            raise OmnigentError(
                "Only the project owner can delete a project; agents can't",
                code=ErrorCode.FORBIDDEN,
            )
        await _require_private_source(request, user_id)
        existing = await _owned_project(project_id, user_id)
        if existing.user_id != user_id:
            raise OmnigentError(
                "Only the project owner can delete a project", code=ErrorCode.FORBIDDEN
            )
        if delete_tickets:
            project = await _owned_project(project_id, user_id)
            if not _is_throwaway_project_name(project.name):
                raise OmnigentError(
                    "Tickets can only be deleted with throwaway projects (a name starting "
                    "with 'zz-' or containing 'throwaway'); ticket history is retained.",
                    code=ErrorCode.CONFLICT,
                )
        deleted = await asyncio.to_thread(
            project_store.delete, project_id, user_id=user_id, delete_tickets=delete_tickets
        )
        if not deleted:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        # Drop the folder from the owner's other connected clients live.
        announce_projects_changed(user_id)
        return {"id": project_id, "object": "project.deleted", "deleted": True}

    def _personas(project: Project, identities: list[ProjectIdentity]) -> list[Mention]:
        personas = [Mention(identity.id, identity.name) for identity in identities]
        if lead_present(project, identities):
            personas.insert(0, Mention(LEAD_IDENTITY_ID, LEAD_NAME))
        return personas

    async def mention_personas(project: Project) -> list[Mention]:
        identities = await asyncio.to_thread(
            project_store.list_identities, project.id, user_id=project.user_id
        )
        return _personas(project, identities)

    async def mention_team(project_id: str, user_id: str | None) -> tuple[Project, list[Mention]]:
        """The project and its personas from the kept team copy, as :func:`_owned_project`."""
        team = await asyncio.to_thread(project_store.get_team, project_id, user_id=user_id)
        if team is None:
            raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
        project, identities = team
        return project, _personas(project, identities)

    async def open_mention_session(
        request: Request, project: Project, mention: Mention
    ) -> str | None:
        """The persona's current session, restored first if it was lost."""
        if mention.id == ORCHESTRATOR_IDENTITY_ID:
            healed, _ = await heal_main_session(request, project)
            state = await main_session_state(healed, conversation_store, permission_store)
            return healed.main_session_id if state == "active" else None
        identity, _ = await ensure_identity_session(request, project, mention.id)
        return identity.active_session_id

    async def mention_people(project: Project) -> list[str]:
        """The owner and shared members, who can be cc'd; none on a single-user server."""
        if project.user_id is None or project.user_id == RESERVED_USER_LOCAL:
            return []
        shares = await asyncio.to_thread(
            project_store.list_shares, project.id, user_id=project.user_id
        )
        return [project.user_id, *(share.user_id for share in shares)]

    if register_mention_targets is not None:
        register_mention_targets(
            PersonaMentionTargets(
                project=_owned_project,
                personas=mention_personas,
                open=open_mention_session,
                people=mention_people,
                team=mention_team,
            )
        )

    return router

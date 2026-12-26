"""A project's identities: named, persistent roles whose sessions do its work.

An identity's ``instructions`` hold only what it does in this project: its
responsibilities, boundaries and conventions. Guidance for the agent in every
project belongs with the agent itself. ``session_overrides`` is a sparse overlay
on the project's session defaults, in the ``projects.config`` key vocabulary.

The project's Lead is the identity with the reserved id :data:`LEAD_IDENTITY_UUID`,
shown in the API as :data:`LEAD_IDENTITY_ID`, so the primary key allows one per
project. The store keeps the data rules: name and size limits, the override
allowlist, and the owner-only rules, checked against the locked project row.
Callers check Manager and Editor levels before calling it. The first reviewer stays
in a scalar setting; extra reviewers are bound to it in a separate setting.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, TypeVar, cast

from sqlalchemy import LargeBinary, delete, select, type_coerce, update
from sqlalchemy.engine import CursorResult
from sqlalchemy.exc import StatementError
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import (
    SqlAgent,
    SqlProject,
    SqlProjectIdentity,
    current_workspace_id,
)
from omnigent.db.enum_codecs import encode_agent_kind
from omnigent.db.envelope import EnvelopedText, EnvelopeSizeError, open_text_envelopes
from omnigent.db.envelope_rows import (
    flush_envelope_rows,
    get_envelope_row,
    select_envelope_rows,
)
from omnigent.db.keyset import keyset_after
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    now_epoch_us,
    run_write_transaction,
)
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.redaction import log_stored_redactions, scan_text
from omnigent.factory.session_ids import UUID_SESSION_IDS, SessionIdCodec, public_session_id
from omnigent.factory.session_overlay import auto_compact_window_value
from omnigent.factory.ticket_store import DELETE_BATCH, Page, parse_id
from omnigent.native.permission_modes import APPROVAL_SKIPPING_PERMISSION_MODES
from omnigent.stores.project_store import FACTORY_CONFIG_KEY
from omnigent.stores.project_store.factory_seal import open_factory_settings
from omnigent.stores.project_store.sqlalchemy_store import (
    decode_config,
    encode_config,
    project_entity,
)

if TYPE_CHECKING:
    # Annotation-only: the runtime type is duck-typed through the store boundary,
    # and importing it here would tie this module to the Factory runtime.
    from omnigent.factory.role_agents import PreparedAgent

#: The Lead's reserved id. Its version digit is 0, so no generated (uuid4) id equals it.
LEAD_IDENTITY_UUID = "00000000000000000000000000000001"
#: The Lead's id in the API, kept from earlier releases so stored links stay valid.
LEAD_IDENTITY_ID = "orchestrator"
LEAD_NAME = "Lead"
#: Factory settings naming identities: the one that receives routed events, the ones
#: that review the project's work, and the retired ones
#: (``{identity_id: {"retired_at": ..., "reason": ...}}``).
ROUTER_SETTING = "router_identity"
#: The identities whose sessions sign off changes for the owner (``approved``), chosen
#: by the owner or a Manager in person. Their names and instructions follow the usual
#: identity editing rules.
#: The first reviewer stays a scalar id so older servers keep recognizing it.
REVIEWER_SETTING = "reviewer_identity"
#: Other reviewers, bound to the first: {"first": identity_id, "ids": [identity_id, ...]}.
EXTRA_REVIEWERS_SETTING = "extra_reviewer_identities"
#: ``True`` from the moment Factory is first turned on, until anyone sets or clears the
#: reviewers or deletes a reviewing role: the Lead's tool may choose them only while it's
#: present. A project set up before it existed never has it, so its reviewers stay a
#: person's to choose.
REVIEWER_CHOICE_OPEN_SETTING = "reviewer_choice_open"
#: Most identities a project may name as its reviewers.
REVIEWER_IDENTITY_MAX = 5
RETIRED_SETTING = "retired_roles"
RETIRE_REASON_MAX_CHARS = 200
#: Most identities a project may define besides its Lead, retired ones included.
IDENTITY_MAX_COUNT = 20
IDENTITY_NAME_MAX_CHARS = 60
IDENTITY_INSTRUCTIONS_MAX_BYTES = 8_000
SESSION_OVERRIDES_MAX_BYTES = 8_192
ROLE_PERMISSION_CLOCKS_SETTING = "role_permission_mode_clocks"
ROLE_PERMISSION_CLOCKS_MAX_BYTES = 4_096
IDENTITY_PAGE_MAX = 100

_STRING_OVERRIDES = frozenset(
    {"host_id", "workspace", "base_branch", "model", "effort", "harness"}
)
#: Keys an identity may override. ``cost_control``, ``subagent_routing`` and
#: ``mcp_services`` hold any JSON value; the rest are typed below.
SESSION_OVERRIDE_KEYS = _STRING_OVERRIDES | {
    "use_worktree",
    "auto_compact_window",
    "cost_control",
    "subagent_routing",
    "mcp_services",
    "permission_mode",
    "terminal_launch_args",
}
#: Keys that choose which code, host and MCP credentials run as the owner, so only the
#: owner sets them; others may set the rest (model, effort, cost and routing). Owner-only
#: rules compare ``projects.user_id``, never a level: a Manager holds MANAGE too.
#: Managers can select existing placement choices only through the identity placement route.
OWNER_ONLY_OVERRIDE_KEYS = frozenset(
    {
        "harness",
        "permission_mode",
        "terminal_launch_args",
        "host_id",
        "workspace",
        "base_branch",
        "use_worktree",
        "mcp_services",
    }
)
_RESERVED_NAMES = frozenset({"lead", "orchestrator"})

_T = TypeVar("_T")
#: ``set_active_session`` without an expected value replaces whatever is bound.
_ANY_SESSION = object()
#: Omitting an agent reference keeps it; explicit None clears it.
UNCHANGED_AGENT = object()


@dataclass(frozen=True)
class ProjectIdentity:
    project_id: str
    id: str
    name: str
    instructions: str
    session_overrides: dict[str, Any]
    active_session_id: str | None
    created_by_session_id: str | None
    created_at: int
    updated_at: int | None
    agent_id: str | None = None

    @property
    def is_lead(self) -> bool:
        return self.id == LEAD_IDENTITY_UUID


def _stored_overrides(stored: str | None) -> dict[str, Any]:
    try:
        overrides = json.loads(stored) if stored else {}
    except ValueError:
        return {}
    return overrides if isinstance(overrides, dict) else {}


def _identity(row: SqlProjectIdentity, session_ids: SessionIdCodec) -> ProjectIdentity:
    overrides = _stored_overrides(row.session_overrides)
    legacy_agent = overrides.get("agent_id")
    agent_id = row.agent_id or (parse_id(legacy_agent) if isinstance(legacy_agent, str) else None)
    return ProjectIdentity(
        project_id=row.project_id,
        id=row.id,
        name=row.name,
        agent_id=agent_id,
        instructions=row.instructions,
        session_overrides=overrides,
        active_session_id=public_session_id(session_ids, row.active_session_id),
        created_by_session_id=public_session_id(session_ids, row.created_by_session_id),
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _project_not_found() -> OmnigentError:
    return OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def _agent_reference(value: object) -> str | None:
    if value is None:
        return None
    parsed = parse_id(value) if isinstance(value, str) else None
    if parsed is None:
        raise _invalid("agent_id must be an agent UUID or null")
    return parsed


def identity_agent_input(
    agent_id: object, overrides: Mapping[str, Any] | None
) -> tuple[object, Mapping[str, Any] | None]:
    """Accept the legacy nested agent input; an explicit top-level value takes precedence."""
    if overrides is None or "agent_id" not in overrides:
        return agent_id, overrides
    remaining = dict(overrides)
    legacy_agent = remaining.pop("agent_id")
    if agent_id is UNCHANGED_AGENT:
        agent_id = _agent_reference(legacy_agent)
    return agent_id, remaining


def _name(name: str) -> str:
    trimmed = " ".join(name.split())
    if not trimmed or len(trimmed) > IDENTITY_NAME_MAX_CHARS:
        raise _invalid(f"identity name must be 1-{IDENTITY_NAME_MAX_CHARS} characters")
    if trimmed.casefold() in _RESERVED_NAMES:
        raise _invalid(f"{trimmed} names the project's Lead")
    return trimmed


def _instructions(text: str) -> str:
    trimmed = text.strip()
    if len(trimmed.encode("utf-8")) > IDENTITY_INSTRUCTIONS_MAX_BYTES:
        raise _invalid(
            f"project-specific instructions exceed {IDENTITY_INSTRUCTIONS_MAX_BYTES} bytes; "
            "guidance for every project belongs in the agent's own instructions"
        )
    return trimmed


def _overrides(overrides: Mapping[str, Any]) -> str | None:
    """Validate *overrides* and return their stored JSON, or ``None`` for none."""
    unknown = sorted(set(overrides) - SESSION_OVERRIDE_KEYS)
    if unknown:
        raise _invalid(f"identities can't override {', '.join(unknown)}")
    for key, value in overrides.items():
        if key in _STRING_OVERRIDES or key == "permission_mode":
            if not isinstance(value, str) or not value:
                raise _invalid(f"{key} must be a non-empty string")
        elif key == "use_worktree" and not isinstance(value, bool):
            raise _invalid("use_worktree must be true or false")
        elif key == "auto_compact_window":
            auto_compact_window_value(value)
        elif key == "terminal_launch_args" and not (
            isinstance(value, list) and all(isinstance(arg, str) for arg in value)
        ):
            raise _invalid("terminal_launch_args must be a list of strings")
        elif value is None:
            raise _invalid(f"omit {key} to inherit the project's setting")
    from omnigent.factory.role_launch import require_role_launch_flags

    require_role_launch_flags(overrides.get("terminal_launch_args"))
    if overrides.get("permission_mode") in APPROVAL_SKIPPING_PERMISSION_MODES:
        raise _invalid("an identity's sessions can't use a mode that skips approval")
    return _serialized_overrides(overrides)


def _serialized_overrides(overrides: Mapping[str, Any]) -> str | None:
    """Encode retained or validated values while enforcing the combined size limit."""
    if not overrides:
        return None
    try:
        stored = json.dumps(dict(overrides), separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError) as exc:
        raise _invalid("session overrides must be JSON values") from exc
    if len(stored.encode("utf-8")) > SESSION_OVERRIDES_MAX_BYTES:
        raise _invalid(f"session overrides exceed {SESSION_OVERRIDES_MAX_BYTES} bytes")
    return stored


def permission_mode_changed_at(settings: Mapping[str, Any], identity: ProjectIdentity) -> int:
    """Use a proven field clock, or conservatively the end of the last identity edit."""
    clocks = settings.get(ROLE_PERMISSION_CLOCKS_SETTING)
    entry = clocks.get(identity.id) if isinstance(clocks, dict) else None
    if (
        isinstance(entry, dict)
        and "mode" in entry
        and "identity_updated_at" in entry
        and entry.get("mode") == identity.session_overrides.get("permission_mode")
        and entry.get("identity_updated_at") == identity.updated_at
        and type(entry.get("at")) is int
        and entry["at"] > 0
    ):
        return entry["at"]
    return (
        (identity.updated_at + 1) * 1_000_000
        if identity.updated_at is not None
        else identity.created_at * 1_000_000
    )


def _store_mode_clock(project: SqlProject, row: SqlProjectIdentity, at: int | None) -> None:
    """Keep bounded clock metadata under the already-locked project's Factory namespace."""
    config = decode_config(project.config)
    settings = _settings(project)
    previous = settings.get(ROLE_PERMISSION_CLOCKS_SETTING)
    clocks = dict(previous) if isinstance(previous, dict) else {}
    if at is None:
        clocks.pop(row.id, None)
    else:
        clocks[row.id] = {
            "mode": _stored_overrides(row.session_overrides).get("permission_mode"),
            "at": at,
            "identity_updated_at": row.updated_at,
        }

    def clock_time(key: str) -> int:
        entry = clocks[key]
        at = entry.get("at") if isinstance(entry, dict) else None
        return at if type(at) is int else 0

    while len(clocks) > IDENTITY_MAX_COUNT + 1:
        clocks.pop(min(clocks, key=clock_time))
    while (
        clocks
        and len(json.dumps(clocks, separators=(",", ":"))) > ROLE_PERMISSION_CLOCKS_MAX_BYTES
    ):
        clocks.pop(min(clocks, key=clock_time))
    if clocks == previous:
        return
    if clocks:
        settings[ROLE_PERMISSION_CLOCKS_SETTING] = clocks
    else:
        settings.pop(ROLE_PERMISSION_CLOCKS_SETTING, None)
    config[FACTORY_CONFIG_KEY] = settings
    try:
        encoded = encode_config(config)
    except OmnigentError:
        # Optional history must not make an otherwise valid role edit exceed the config cap.
        settings.pop(ROLE_PERMISSION_CLOCKS_SETTING, None)
        encoded = encode_config(config)
    project.config = encoded


def _owner_only_changes(before: str | None, after: str | None) -> list[str]:
    old, new = _stored_overrides(before), _stored_overrides(after)
    return sorted(
        key
        for key in OWNER_ONLY_OVERRIDE_KEYS
        if json.dumps(old.get(key), sort_keys=True) != json.dumps(new.get(key), sort_keys=True)
    )


def _require_owner_in_person(
    project: SqlProject | Project,
    actor_user_id: str | None,
    by_agent: bool,
    keys: list[str],
    verb: str,
) -> None:
    """Owner-only overrides choose what runs with the owner's credentials, so only
    the owner, in person, sets them."""
    if keys and (by_agent or project.user_id != actor_user_id):
        raise OmnigentError(
            f"Only the project owner, in person, can {verb} {', '.join(keys)}",
            code=ErrorCode.FORBIDDEN,
        )


def _require_attributable(project: SqlProject | Project, actor_user_id: str | None) -> None:
    """Without a user only a single-user server's owner, who has none, may write."""
    if actor_user_id is None and project.user_id is not None:
        raise OmnigentError(
            "Only a signed-in person can change identities", code=ErrorCode.FORBIDDEN
        )


def protected_identities(settings: Mapping[str, Any]) -> dict[str, str]:
    """Identities agents cannot edit: the Lead, the router and every reviewer, by stored id."""
    protected = {LEAD_IDENTITY_UUID: "the Lead"}
    router = settings.get(ROUTER_SETTING)
    if isinstance(router, str):
        protected.setdefault(router, "the identity that receives the project's routed events")
    for reviewer in reviewer_identities(settings):
        protected.setdefault(reviewer, "one of the project's reviewers")
    return protected


def _settings(project: SqlProject) -> dict[str, Any]:
    settings = decode_config(project.config).get(FACTORY_CONFIG_KEY)
    return open_factory_settings(settings) if isinstance(settings, dict) else {}


def identity_key(identity_id: str | None) -> str | None:
    """The stored id for an API identity id, the Lead's included, or ``None``."""
    if identity_id == LEAD_IDENTITY_ID:
        return LEAD_IDENTITY_UUID
    return parse_id(identity_id)


def api_identity_id(identity_id: str) -> str:
    """How the API shows a stored identity id."""
    return LEAD_IDENTITY_ID if identity_id == LEAD_IDENTITY_UUID else identity_id


def retired_identities(settings: Mapping[str, Any]) -> dict[str, Any]:
    """The retired identities in a project's Factory *settings*, by stored id."""
    retired = settings.get(RETIRED_SETTING)
    return dict(retired) if isinstance(retired, dict) else {}


def effective_router(settings: Mapping[str, Any], identity_ids: list[str]) -> str | None:
    """Who receives routed events: the chosen identity, else the Lead, else the oldest.

    :param identity_ids: The project's identities, oldest first, as stored ids.
    """
    retired = retired_identities(settings)
    present = [identity_id for identity_id in identity_ids if identity_id not in retired]
    chosen = settings.get(ROUTER_SETTING)
    if chosen in present:
        return chosen
    if LEAD_IDENTITY_UUID in present:
        return LEAD_IDENTITY_UUID
    return present[0] if present else None


def named_reviewers(value: object) -> tuple[str, ...] | None:
    """Parse reviewer request input as ordered ids, or return None for malformed input."""
    if isinstance(value, str):
        return (value,)
    if isinstance(value, list) and all(isinstance(entry, str) for entry in value):
        return tuple(value)
    return None


def reviewer_settings(identity_ids: Sequence[str]) -> dict[str, Any]:
    """Store the first reviewer as a scalar and bind any extras to that first id.

    Null values remove settings when the owner clears or shortens the list.
    """
    first = identity_ids[0] if identity_ids else None
    return {
        REVIEWER_SETTING: first,
        EXTRA_REVIEWERS_SETTING: {"first": first, "ids": list(identity_ids[1:])}
        if len(identity_ids) > 1
        else None,
    }


def extra_reviewer_identities(settings: Mapping[str, Any]) -> tuple[str, ...]:
    """Read well-formed extras only while they still belong to the current first id."""
    first = settings.get(REVIEWER_SETTING)
    extra = settings.get(EXTRA_REVIEWERS_SETTING)
    if not (
        isinstance(first, str)
        and parse_id(first) == first
        and isinstance(extra, dict)
        and set(extra) == {"first", "ids"}
        and extra["first"] == first
        and isinstance(extra["ids"], list)
        and 1 <= len(extra["ids"]) < REVIEWER_IDENTITY_MAX
        and all(isinstance(entry, str) and parse_id(entry) == entry for entry in extra["ids"])
    ):
        return ()
    ids = extra["ids"]
    if first in ids or len(set(ids)) != len(ids):
        return ()
    return tuple(ids)


def normalize_extra_reviewers(session: Session, project_id: str, settings: dict[str, Any]) -> bool:
    """Drop inherited extras that are stale, retired or missing before a write.

    The caller holds the project row's lock. Normalize before restoring a role so
    restoration alone cannot give it reviewer authority again.
    """
    if EXTRA_REVIEWERS_SETTING not in settings:
        return False
    retired = retired_identities(settings)
    present = set(identity_ids(session, project_id))
    extras = [
        entry
        for entry in extra_reviewer_identities(settings)
        if entry in present and entry not in retired
    ]
    normalized = {"first": settings.get(REVIEWER_SETTING), "ids": extras} if extras else None
    if normalized == settings[EXTRA_REVIEWERS_SETTING]:
        return False
    if normalized is None:
        settings.pop(EXTRA_REVIEWERS_SETTING)
    else:
        settings[EXTRA_REVIEWERS_SETTING] = normalized
    return True


def reviewer_identities(
    settings: Mapping[str, Any], *, present: Sequence[str] | None = None
) -> tuple[str, ...]:
    """The current reviewers, in the owner's order, without retired identities.

    A stale or malformed extra setting grants no authority. A list in the scalar
    setting is malformed too, so it grants no reviewer authority. When the caller
    has read the project's identities, *present* also excludes deleted or unknown ids.
    """
    first = settings.get(REVIEWER_SETTING)
    if not isinstance(first, str) or parse_id(first) != first:
        return ()
    retired = retired_identities(settings)
    return tuple(
        entry
        for entry in (first, *extra_reviewer_identities(settings))
        if entry not in retired and (present is None or entry in present)
    )


def reviewer_identity(settings: Mapping[str, Any]) -> str | None:
    """The first of the project's reviewers, if any, for work that goes to just one,
    such as relaying a worker's comment on a ticket in review to the Reviewer."""
    reviewers = reviewer_identities(settings)
    return reviewers[0] if reviewers else None


def identity_ids(session: Session, project_id: str) -> list[str]:
    """The project's identity ids, oldest first; the count cap keeps this one page."""
    stmt = (
        select(SqlProjectIdentity.id)
        .with_hint(
            SqlProjectIdentity, "FORCE INDEX (ix_project_identities_created)", dialect_name="mysql"
        )
        .where(
            SqlProjectIdentity.workspace_id == current_workspace_id(),
            SqlProjectIdentity.project_id == project_id,
        )
        .order_by(SqlProjectIdentity.created_at, SqlProjectIdentity.id)
        .limit(IDENTITY_MAX_COUNT + 2)
    )
    return list(session.scalars(stmt))


def _forget_identity(session: Session, project: SqlProject, identity_id: str) -> None:
    """Drop the Factory settings that name a deleted identity."""
    config = decode_config(project.config)
    if not isinstance(config.get(FACTORY_CONFIG_KEY), dict):
        return
    settings = open_factory_settings(config[FACTORY_CONFIG_KEY])
    clocks = settings.get(ROLE_PERMISSION_CLOCKS_SETTING)
    clock_pruned = isinstance(clocks, dict) and identity_id in clocks
    if clock_pruned:
        clocks = {key: value for key, value in clocks.items() if key != identity_id}
        if clocks:
            settings[ROLE_PERMISSION_CLOCKS_SETTING] = clocks
        else:
            settings.pop(ROLE_PERMISSION_CLOCKS_SETTING, None)
    normalized = normalize_extra_reviewers(session, project.id, settings)
    retired = retired_identities(settings)
    named = retired.pop(identity_id, None) is not None
    if named and retired:
        settings[RETIRED_SETTING] = retired
    elif named:
        settings.pop(RETIRED_SETTING)
    if settings.get(ROUTER_SETTING) == identity_id:
        settings.pop(ROUTER_SETTING)
        named = True
    first = settings.get(REVIEWER_SETTING)
    reviewers = (first, *extra_reviewer_identities(settings)) if isinstance(first, str) else ()
    if identity_id in reviewers:
        for key, value in reviewer_settings(
            [entry for entry in reviewers if entry != identity_id]
        ).items():
            if value is None:
                settings.pop(key, None)
            else:
                settings[key] = value
        # Only a person deletes a role, so dropping a reviewer is a person's choice too.
        settings.pop(REVIEWER_CHOICE_OPEN_SETTING, None)
        named = True
    if named or normalized or clock_pruned:
        config[FACTORY_CONFIG_KEY] = settings
        project.config = encode_config(config)
        project.updated_at = now_epoch()


def _sized(write: Callable[[], _T]) -> _T:
    try:
        return write()
    except EnvelopeSizeError as exc:
        raise _invalid(str(exc)) from exc
    except StatementError as exc:
        if isinstance(exc.orig, ValueError):
            raise _invalid(str(exc.orig)) from exc
        raise


def _locked_project(session: Session, project_id: str) -> SqlProject:
    """The project row, locked so its identities' count and names stay consistent."""
    row = session.get(SqlProject, (current_workspace_id(), project_id), with_for_update=True)
    if row is None:
        raise _project_not_found()
    return row


def _require_owner(project: SqlProject, actor_user_id: str | None, action: str) -> None:
    """Refuse anyone but the owner (``projects.user_id``), Managers included."""
    if project.user_id != actor_user_id:
        raise OmnigentError(f"Only the project owner can {action}", code=ErrorCode.FORBIDDEN)


def insert_lead_if_missing(session: Session, project_id: str) -> SqlProjectIdentity:
    """Create the project's Lead, inheriting every project default, unless it has one.

    The caller holds the project row lock.
    """
    key = (current_workspace_id(), project_id, LEAD_IDENTITY_UUID)
    row = get_envelope_row(session, SqlProjectIdentity, key)
    if row is None:
        row = SqlProjectIdentity(
            project_id=project_id,
            id=LEAD_IDENTITY_UUID,
            name=LEAD_NAME,
            instructions="",
            session_overrides=None,
            created_at=now_epoch(),
        )
        session.add(row)
        flush_envelope_rows(session)
    return row


def delete_project_identities_batch(session: Session, project_id: str) -> int:
    """Remove at most one bounded batch in the caller's transaction."""
    ids = list(
        session.scalars(
            select(SqlProjectIdentity.id)
            .with_hint(SqlProjectIdentity, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
            .where(
                SqlProjectIdentity.workspace_id == current_workspace_id(),
                SqlProjectIdentity.project_id == project_id,
            )
            .order_by(SqlProjectIdentity.id)
            .limit(DELETE_BATCH)
        )
    )
    if ids:
        session.execute(
            delete(SqlProjectIdentity)
            .prefix_with(
                "/* queryName=omnigent.factory.identity_store.delete_project_identities */",
                dialect="mysql",
            )
            .where(
                SqlProjectIdentity.workspace_id == current_workspace_id(),
                SqlProjectIdentity.project_id == project_id,
                SqlProjectIdentity.id.in_(ids),
            )
        )
    return len(ids)


class SqlAlchemyProjectIdentityStore:
    """Project identities on the shared Omnigent database.

    :param storage_location: SQLAlchemy database URI, e.g. ``"sqlite:///omnigent.db"``.
    :param session_ids: How the deployment's session ids are stored.
    """

    def __init__(
        self, storage_location: str, *, session_ids: SessionIdCodec = UUID_SESSION_IDS
    ) -> None:
        self._session_ids = session_ids
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.factory.identity_store"
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine, query_name_prefix="omnigent.factory.identity_store", immediate=True
        )

    @staticmethod
    def _key(project_id: str, identity_id: str) -> tuple[int, str, str] | None:
        project, identity = parse_id(project_id), identity_key(identity_id)
        if project is None or identity is None:
            return None
        return (current_workspace_id(), project, identity)

    def get_lead(self, project_id: str, *, actor_user_id: str | None) -> ProjectIdentity:
        """Return the project's Lead. Only the owner may call this.

        The owner's first enable creates the Lead; this method only returns it.
        """
        parsed = parse_id(project_id)
        if parsed is None:
            raise _project_not_found()
        project_id = parsed

        def write(session: Session) -> ProjectIdentity:
            require_active_account(session, actor_user_id)
            _require_owner(
                _locked_project(session, project_id), actor_user_id, "get the Lead this way"
            )
            lead = get_envelope_row(
                session,
                SqlProjectIdentity,
                (current_workspace_id(), project_id, LEAD_IDENTITY_UUID),
            )
            if lead is None:
                raise OmnigentError(
                    "Turn Factory on for the project first; that creates its Lead.",
                    code=ErrorCode.CONFLICT,
                )
            return _identity(lead, self._session_ids)

        return run_write_transaction(self._session_immediate, "get_project_lead", write)

    def _creation_fields(
        self,
        *,
        name: str,
        instructions: str,
        session_overrides: Mapping[str, Any] | None,
        agent_id: object,
        created_by_session_id: str | None,
    ) -> tuple[str, str, str | None, str | None, str | None, list[dict[str, Any]]]:
        """The canonical values a create stores: validated, and — for a role an agent
        creates — redacted. *found* reports the scanner rules that hit."""
        stored_name, stored_instructions = _name(name), _instructions(instructions)
        agent_id, session_overrides = identity_agent_input(agent_id, session_overrides)
        stored_overrides = _overrides(session_overrides or {})
        chosen_agent = _agent_reference(None if agent_id is UNCHANGED_AGENT else agent_id)
        creator = self._session_ids.to_stored(created_by_session_id)
        if created_by_session_id and creator is None:
            raise _invalid("created_by_session_id is not a session id")
        found: list[dict[str, Any]] = []
        if creator is not None:
            stored_name = _name(scan_text(stored_name, "identity.name", found))
            stored_instructions = _instructions(
                scan_text(stored_instructions, "identity.instructions", found)
            )
        return stored_name, stored_instructions, stored_overrides, chosen_agent, creator, found

    def _refuse_creation(
        self,
        session: Session,
        project: SqlProject | Project,
        *,
        actor_user_id: str | None,
        by_agent: bool,
        stored_overrides: str | None,
        chosen_agent: str | None,
        stored_name: str,
    ) -> None:
        """The checks a create runs against the project's rows: attribution, the
        owner-only rules, the identity cap and the name. *session* holds those
        rows, locked by a create and unlocked by a precheck."""
        _require_attributable(project, actor_user_id)
        _require_owner_in_person(
            project,
            actor_user_id,
            by_agent,
            _owner_only_changes(None, stored_overrides)
            + (["agent_id"] if chosen_agent is not None else []),
            "set",
        )
        names = self._other_names(session, project.id, exclude_id=None)
        if len(names) >= IDENTITY_MAX_COUNT:
            raise _invalid(
                f"A project can have at most {IDENTITY_MAX_COUNT} identities besides its "
                "Lead, retired ones included; delete one, such as an old retired "
                "identity, to free a slot"
            )
        if stored_name.casefold() in names:
            raise OmnigentError(
                f"An identity named {stored_name!r} already exists",
                code=ErrorCode.ALREADY_EXISTS,
            )

    def check_identity_creation(
        self,
        project_id: str,
        *,
        actor_user_id: str | None,
        name: str,
        instructions: str = "",
        session_overrides: Mapping[str, Any] | None = None,
        created_by_session_id: str | None = None,
        agent_id: object = UNCHANGED_AGENT,
        project: Project | None = None,
    ) -> None:
        """Every check a create makes, answered once without writing.

        A role's agent bundle is copied before its create runs — the copy must be
        stored by the time the create's transaction inserts the agent's row — so
        this lets a caller refuse a create before it spends the copy. It reads
        nothing under a lock; the create re-runs every check under the project's,
        where a concurrent writer can still refuse it.

        A caller that already loaded the project passes it as *project*, so the
        precheck never re-reads a row its caller just read; the unlocked snapshot
        establishes no consistency boundary either way, and the create's locked
        revalidation is what answers races.

        :raises OmnigentError: What :meth:`create_identity` raises, short of races.
        """
        parsed = parse_id(project_id)
        if parsed is None:
            raise _project_not_found()
        project_id = parsed
        stored_name, _instructions_stored, stored_overrides, chosen_agent, creator, _found = (
            self._creation_fields(
                name=name,
                instructions=instructions,
                session_overrides=session_overrides,
                agent_id=agent_id,
                created_by_session_id=created_by_session_id,
            )
        )

        def check(session: Session) -> None:
            require_active_account(session, actor_user_id)
            snapshot = project
            if snapshot is None:
                snapshot = session.get(SqlProject, (current_workspace_id(), project_id))
                if snapshot is None:
                    raise _project_not_found()
            self._refuse_creation(
                session,
                snapshot,
                actor_user_id=actor_user_id,
                by_agent=creator is not None,
                stored_overrides=stored_overrides,
                chosen_agent=chosen_agent,
                stored_name=stored_name,
            )

        with self._session("check_project_identity") as session:
            check(session)

    def create_identity(
        self,
        project_id: str,
        *,
        actor_user_id: str | None,
        name: str,
        instructions: str = "",
        session_overrides: Mapping[str, Any] | None = None,
        created_by_session_id: str | None = None,
        agent_id: object = UNCHANGED_AGENT,
        identity_id: str | None = None,
        minted_agent: PreparedAgent | None = None,
    ) -> ProjectIdentity:
        """Create an identity; *created_by_session_id* marks one an agent made.

        *minted_agent* stores the role's own agent, one Factory copied for it,
        which is no owner-only choice: a role anyone may create still gets one.
        Its row is inserted in this create's transaction, after the locked
        checks — the agent store shares the Omnigent database — so a create the
        lock refuses leaves no agent behind, only a bundle copy nothing
        references. A chosen *agent_id* stays owner-only, in person, as before.

        :raises OmnigentError: ``NOT_FOUND`` without the project, ``FORBIDDEN`` for an
            owner-only override set by anyone but the owner in person, or without a
            user on a project someone owns; ``ALREADY_EXISTS`` for a taken name, and
            ``INVALID_INPUT`` for a bad value or a full project.
        """
        parsed = parse_id(project_id)
        if parsed is None:
            raise _project_not_found()
        project_id = parsed
        (
            stored_name,
            stored_instructions,
            stored_overrides,
            chosen_agent,
            creator,
            found,
        ) = self._creation_fields(
            name=name,
            instructions=instructions,
            session_overrides=session_overrides,
            agent_id=agent_id,
            created_by_session_id=created_by_session_id,
        )
        stored_agent = chosen_agent
        if minted_agent is not None:
            if stored_agent is not None:
                raise _invalid("a role takes a chosen agent or its own, not both")
            stored_agent = _agent_reference(minted_agent.agent_id)

        def write(session: Session) -> ProjectIdentity:
            require_active_account(session, actor_user_id)
            self._refuse_creation(
                session,
                _locked_project(session, project_id),
                actor_user_id=actor_user_id,
                by_agent=creator is not None,
                stored_overrides=stored_overrides,
                chosen_agent=chosen_agent,
                stored_name=stored_name,
            )
            row = SqlProjectIdentity(
                project_id=project_id,
                # The caller draws the id up front when the role's agent
                # derives from it; everyone else gets a fresh one here.
                id=identity_id if identity_id is not None else uuid.uuid4().hex,
                name=stored_name,
                instructions=stored_instructions,
                session_overrides=stored_overrides,
                agent_id=stored_agent,
                created_by_session_id=creator,
                created_at=now_epoch(),
            )
            session.add(row)
            if minted_agent is not None:
                agent_row = SqlAgent(
                    id=minted_agent.agent_id,
                    created_at=now_epoch(),
                    name=minted_agent.name,
                    bundle_location=minted_agent.bundle_location,
                    version=1,
                    kind=encode_agent_kind("user"),
                    description=minted_agent.description,
                    created_by=minted_agent.owner,
                )
                agent_row.project_id = project_id
                session.add(agent_row)
            flush_envelope_rows(session)
            return _identity(row, self._session_ids)

        identity = _sized(
            lambda: run_write_transaction(
                self._session_immediate, "insert_project_identity", write
            )
        )
        log_stored_redactions(project_id, found)
        return identity

    @staticmethod
    def _other_names(session: Session, project_id: str, *, exclude_id: str | None) -> set[str]:
        """Read at most one more name than the cap, excluding the Lead.

        Filter the Lead in Python to avoid a not-equal query filter and decrypting its name.
        """
        stmt = (
            select(SqlProjectIdentity.id, type_coerce(SqlProjectIdentity.name, LargeBinary))
            .with_hint(SqlProjectIdentity, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
            .where(
                SqlProjectIdentity.workspace_id == current_workspace_id(),
                SqlProjectIdentity.project_id == project_id,
            )
            .limit(IDENTITY_MAX_COUNT + 2)
        )
        rows = [
            row
            for row in session.execute(stmt.order_by(SqlProjectIdentity.id))
            if row[0] != LEAD_IDENTITY_UUID
        ][: IDENTITY_MAX_COUNT + 1]
        column_type = SqlProjectIdentity.__table__.c.name.type
        assert isinstance(column_type, EnvelopedText)
        names = open_text_envelopes(
            current_workspace_id(),
            [row[1] for row in rows],
            max_stored_bytes=column_type.max_stored_bytes,
            domain=column_type.domain,
        )
        return {
            name.casefold() for row, name in zip(rows, names, strict=True) if row[0] != exclude_id
        }

    def identity_exists(self, project_id: str, identity_id: str) -> bool:
        """Check the identity's primary key without opening its private role fields."""
        key = self._key(project_id, identity_id)
        if key is None:
            return False
        with self._session("check_project_identity_exists") as session:
            return (
                session.scalar(
                    select(SqlProjectIdentity.id).where(
                        SqlProjectIdentity.workspace_id == key[0],
                        SqlProjectIdentity.project_id == key[1],
                        SqlProjectIdentity.id == key[2],
                    )
                )
                is not None
            )

    def get_identity(
        self,
        project_id: str,
        identity_id: str,
        *,
        session: Session | None = None,
        lock: bool = False,
    ) -> ProjectIdentity | None:
        """Read one identity, optionally on and locked by the caller's transaction."""
        key = self._key(project_id, identity_id)
        if key is None:
            return None
        if session is not None:
            row = get_envelope_row(session, SqlProjectIdentity, key, with_for_update=lock)
            return _identity(row, self._session_ids) if row is not None else None
        with self._session("select_project_identity") as session:
            row = get_envelope_row(session, SqlProjectIdentity, key)
            return _identity(row, self._session_ids) if row is not None else None

    def active_session_names(self, project_id: str, session_ids: Sequence[str]) -> dict[str, str]:
        """Read only names and active sessions from the project's bounded role range."""
        parsed = parse_id(project_id)
        if parsed is None or not session_ids:
            return {}
        identity = SqlProjectIdentity
        statement = (
            select(type_coerce(identity.name, LargeBinary), identity.active_session_id)
            .with_hint(
                identity, "FORCE INDEX (ix_project_identities_created)", dialect_name="mysql"
            )
            .where(
                identity.workspace_id == current_workspace_id(),
                identity.project_id == parsed,
            )
            .order_by(identity.created_at, identity.id)
            .limit(IDENTITY_MAX_COUNT + 1)
        )
        requested = set(session_ids)
        with self._session("read_active_session_role_names") as session:
            rows = [
                (name, self._session_ids.to_public(active))
                for name, active in session.execute(statement)
                if active is not None and self._session_ids.to_public(active) in requested
            ]
        column_type = identity.__table__.c.name.type
        assert isinstance(column_type, EnvelopedText)
        names = open_text_envelopes(
            current_workspace_id(),
            [name for name, _ in rows],
            max_stored_bytes=column_type.max_stored_bytes,
            domain=column_type.domain,
        )
        return {active: name for (_, active), name in zip(rows, names, strict=True)}

    def list_identities(
        self, project_id: str, *, after: str | None = None, limit: int = 50
    ) -> Page[ProjectIdentity]:
        """A project's identities in creation order (``ix_project_identities_created``)."""
        if limit < 1:
            raise _invalid("limit must be positive")
        limit = min(limit, IDENTITY_PAGE_MAX)
        parsed = parse_id(project_id)
        if parsed is None:
            return Page([])
        stmt = select(SqlProjectIdentity).where(
            SqlProjectIdentity.workspace_id == current_workspace_id(),
            SqlProjectIdentity.project_id == parsed,
        )
        stmt = stmt.with_hint(
            SqlProjectIdentity, "FORCE INDEX (ix_project_identities_created)", dialect_name="mysql"
        )
        if after is not None:
            created_at, _, last_id = after.partition(":")
            cursor_id = parse_id(last_id)
            if (
                re.fullmatch(r"[0-9]{1,19}", created_at) is None
                or int(created_at) > 2**63 - 1
                or cursor_id is None
            ):
                raise _invalid("malformed cursor")
            stmt = stmt.where(
                keyset_after(
                    self._engine.dialect.name,
                    (SqlProjectIdentity.created_at, SqlProjectIdentity.id),
                    (int(created_at), cursor_id),
                )
            )
        stmt = stmt.order_by(SqlProjectIdentity.created_at, SqlProjectIdentity.id).limit(limit + 1)
        with self._session("list_project_identities") as session:
            rows = select_envelope_rows(session, stmt, SqlProjectIdentity)
        page = rows[:limit]
        cursor = f"{page[-1].created_at}:{page[-1].id}" if len(rows) > limit else None
        return Page([_identity(row, self._session_ids) for row in page], cursor)

    def update_placement(
        self,
        project_id: str,
        identity_id: str,
        *,
        actor_user_id: str | None,
        expected: Mapping[str, Any],
        authorize: Callable[[Project, Session], None],
        resolve: Callable[
            [Project, ProjectIdentity, Sequence[ProjectIdentity]], Mapping[str, Any]
        ],
    ) -> tuple[ProjectIdentity, bool]:
        key = self._key(project_id, identity_id)
        if key is None:
            raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)

        def write(session: Session) -> tuple[ProjectIdentity, bool]:
            require_active_account(session, actor_user_id)
            project_row = _locked_project(session, key[1])
            project = project_entity(project_row)
            authorize(project, session)
            rows = select_envelope_rows(
                session,
                select(SqlProjectIdentity)
                .with_hint(
                    SqlProjectIdentity,
                    "FORCE INDEX (ix_project_identities_created)",
                    dialect_name="mysql",
                )
                .where(
                    SqlProjectIdentity.workspace_id == current_workspace_id(),
                    SqlProjectIdentity.project_id == key[1],
                )
                .order_by(SqlProjectIdentity.created_at, SqlProjectIdentity.id)
                .limit(IDENTITY_MAX_COUNT + 1)
                .with_for_update(),
                SqlProjectIdentity,
            )
            row = next((row for row in rows if row.id == key[2]), None)
            if row is None:
                raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
            identity = _identity(row, self._session_ids)
            placement_keys = {"host_id", "workspace", "use_worktree", "base_branch"}
            current = {key: identity.session_overrides.get(key) for key in placement_keys}
            current["agent_id"] = identity.agent_id
            if current != dict(expected):
                return identity, False
            changes = resolve(
                project,
                identity,
                [_identity(item, self._session_ids) for item in rows],
            )
            if set(changes) - (placement_keys | {"agent_id", "harness"}):
                raise _invalid("Only placement and agent choices can change on this route")
            agent_changed = (
                "agent_id" in changes
                and _agent_reference(changes["agent_id"]) != identity.agent_id
            )
            if "harness" in changes and not agent_changed:
                raise _invalid("A harness repair requires an agent change")
            _overrides(
                {
                    field: value
                    for field, value in changes.items()
                    if field != "agent_id" and value is not None
                }
            )
            overrides = dict(identity.session_overrides)
            overrides.pop("agent_id", None)
            row.agent_id = identity.agent_id
            for field, value in changes.items():
                if field == "agent_id":
                    row.agent_id = _agent_reference(value)
                elif value is None:
                    overrides.pop(field, None)
                else:
                    overrides[field] = value
            row.session_overrides = _serialized_overrides(overrides)
            row.updated_at = now_epoch()
            settings = _settings(project_row)
            clocks = settings.get(ROLE_PERMISSION_CLOCKS_SETTING)
            if (isinstance(clocks, dict) and identity.id in clocks) or identity.updated_at is None:
                _store_mode_clock(project_row, row, permission_mode_changed_at(settings, identity))
            flush_envelope_rows(session)
            return _identity(row, self._session_ids), True

        return _sized(
            lambda: run_write_transaction(
                self._session_immediate, "update_identity_placement", write
            )
        )

    def update_identity(
        self,
        project_id: str,
        identity_id: str,
        *,
        actor_user_id: str | None,
        by_agent: bool = False,
        caller_session_id: str | None = None,
        name: str | None = None,
        instructions: str | None = None,
        session_overrides: Mapping[str, Any] | None = None,
        agent_id: object = UNCHANGED_AGENT,
        agent_id_if_unset: str | None = None,
        on_updated: Callable[[ProjectIdentity, ProjectIdentity], None] | None = None,
    ) -> ProjectIdentity | None:
        """Change the given fields; replace the editable session override overlay.

        Managers in person edit protected identities: the Lead, router and Reviewer.
        The verified current router may also edit their names and instructions.
        An agent (*by_agent*) may edit any unprotected identity, whoever created it,
        but never its owner-only overrides. Omitted owner-only keys are preserved
        unless the owner edits in person. The Lead keeps its name.

        *agent_id_if_unset* claims that agent id, inside this write transaction,
        only while the identity still names none: a Factory mint for a fresh Lead
        lands this way, and an agent the owner chose while it was minted stands.
        It is not a person's choice, so it needs no owner-in-person check.

        :returns: The identity, or ``None`` when it doesn't exist.
        :param on_updated: Receives the before and after snapshots after commit.
        """
        key = self._key(project_id, identity_id)
        if key is None:
            return None
        stored_name = _name(name) if name is not None else None
        stored_instructions = _instructions(instructions) if instructions is not None else None
        stored_claim = (
            _agent_reference(agent_id_if_unset) if agent_id_if_unset is not None else None
        )
        found: list[dict[str, Any]] = []
        if by_agent:
            if stored_name is not None:
                stored_name = _name(scan_text(stored_name, "identity.name", found))
            if stored_instructions is not None:
                stored_instructions = _instructions(
                    scan_text(stored_instructions, "identity.instructions", found)
                )
        agent_id, session_overrides = identity_agent_input(agent_id, session_overrides)
        stored_overrides = _overrides(session_overrides) if session_overrides is not None else None

        def write(session: Session) -> tuple[ProjectIdentity, ProjectIdentity] | None:
            require_active_account(session, actor_user_id)
            project = _locked_project(session, key[1])
            _require_attributable(project, actor_user_id)
            row = get_envelope_row(session, SqlProjectIdentity, key)
            if row is None:
                return None
            previous = _identity(row, self._session_ids)
            settings = _settings(project)
            mode_changed_at = permission_mode_changed_at(settings, previous)
            clocks = settings.get(ROLE_PERMISSION_CLOCKS_SETTING)
            refresh_clock = (
                isinstance(clocks, dict) and previous.id in clocks
            ) or previous.updated_at is None
            protected = protected_identities(settings)
            router = effective_router(settings, identity_ids(session, key[1]))
            if router is not None:
                protected.setdefault(
                    router, "the identity that receives the project's routed events"
                )
            if by_agent and (role := protected.get(row.id)) is not None:
                router_text_edit = False
                if (
                    caller_session_id is not None
                    and router is not None
                    and agent_id is UNCHANGED_AGENT
                    and session_overrides is None
                ):
                    active_session_id = session.scalar(
                        select(SqlProjectIdentity.active_session_id)
                        .where(
                            SqlProjectIdentity.workspace_id == key[0],
                            SqlProjectIdentity.project_id == key[1],
                            SqlProjectIdentity.id == router,
                        )
                        .with_for_update()
                    )
                    router_text_edit = (
                        active_session_id is not None
                        and active_session_id == self._session_ids.to_stored(caller_session_id)
                    )
                if not router_text_edit:
                    raise OmnigentError(
                        f"Only a Manager in person can edit {role}", code=ErrorCode.FORBIDDEN
                    )
            if stored_name is not None and stored_name != row.name:
                if row.id == LEAD_IDENTITY_UUID:
                    raise _invalid("the Lead can't be renamed")
                if stored_name.casefold() in self._other_names(session, key[1], exclude_id=row.id):
                    raise OmnigentError(
                        f"An identity named {stored_name!r} already exists",
                        code=ErrorCode.ALREADY_EXISTS,
                    )
                row.name = stored_name
            if stored_instructions is not None and stored_instructions != row.instructions:
                row.instructions = stored_instructions
            # Canonicalize old rows even when this edit only changes ordinary metadata.
            row.agent_id = previous.agent_id
            remaining = _stored_overrides(row.session_overrides)
            if "agent_id" in remaining:
                remaining.pop("agent_id")
                row.session_overrides = _serialized_overrides(remaining)
            if agent_id is not UNCHANGED_AGENT:
                _require_owner_in_person(project, actor_user_id, by_agent, ["agent_id"], "set")
                row.agent_id = _agent_reference(agent_id)
            elif stored_claim is not None and row.agent_id is None:
                row.agent_id = stored_claim
            if session_overrides is not None:
                next_overrides = stored_overrides
                if by_agent or project.user_id != actor_user_id:
                    kept = {
                        key: value
                        for key, value in _stored_overrides(row.session_overrides).items()
                        if key in OWNER_ONLY_OVERRIDE_KEYS and key not in session_overrides
                    }
                    next_overrides = _serialized_overrides({**kept, **session_overrides})
                _require_owner_in_person(
                    project,
                    actor_user_id,
                    by_agent,
                    _owner_only_changes(row.session_overrides, next_overrides),
                    "change",
                )
                if previous.session_overrides.get("permission_mode") != _stored_overrides(
                    next_overrides
                ).get("permission_mode"):
                    mode_changed_at = now_epoch_us()
                    refresh_clock = True
                row.session_overrides = next_overrides
            row.updated_at = now_epoch()
            if refresh_clock:
                _store_mode_clock(project, row, mode_changed_at)
            flush_envelope_rows(session)
            return previous, _identity(row, self._session_ids)

        result = _sized(
            lambda: run_write_transaction(
                self._session_immediate, "update_project_identity", write
            )
        )
        if result is not None:
            log_stored_redactions(key[1], found)
            if on_updated is not None:
                on_updated(*result)
            return result[1]
        return None

    def claim_role_agent(
        self,
        project_id: str,
        identity_id: str,
        *,
        expected_agent_id: str | None,
        agent_id: str,
    ) -> ProjectIdentity | None:
        """Give the role *agent_id*, but only while it still runs *expected_agent_id*.

        A session start claims its role's own copy of the host's native default
        this way. The check and the write share the project-locked transaction, so
        an agent the owner chose meanwhile stands: nothing is written, and the
        role comes back as it is. A start is no person's choice, so no owner check.

        :returns: The role as stored after the claim, or ``None`` when it doesn't exist.
        """
        key = self._key(project_id, identity_id)
        if key is None:
            return None
        stored_claim = _agent_reference(agent_id)

        def write(session: Session) -> ProjectIdentity | None:
            _locked_project(session, key[1])
            row = get_envelope_row(session, SqlProjectIdentity, key)
            if row is None:
                return None
            current = _identity(row, self._session_ids)
            if current.agent_id != expected_agent_id:
                return current
            row.agent_id = stored_claim
            flush_envelope_rows(session)
            return _identity(row, self._session_ids)

        return _sized(
            lambda: run_write_transaction(
                self._session_immediate, "claim_project_identity_agent", write
            )
        )

    def prepare_session_start[T](
        self, project_id: str, identity_id: str, prepare: Callable[[ProjectIdentity], T]
    ) -> T:
        """Check a start and snapshot its binding under the role's row lock."""
        key = self._key(project_id, identity_id)
        if key is None:
            raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)

        def read(session: Session) -> T:
            row = get_envelope_row(session, SqlProjectIdentity, key, with_for_update=True)
            if row is None:
                raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
            return prepare(_identity(row, self._session_ids))

        return run_write_transaction(
            self._session_immediate, "prepare_project_identity_session", read
        )

    def release_active_session(self, project_id: str, identity_id: str, session_id: str) -> bool:
        """Clear a deleted session's binding only while it still owns it."""
        key = self._key(project_id, identity_id)
        active = self._session_ids.to_stored(session_id)
        if key is None or active is None:
            return False

        def write(session: Session) -> bool:
            changed = session.execute(
                update(SqlProjectIdentity)
                .where(
                    SqlProjectIdentity.workspace_id == key[0],
                    SqlProjectIdentity.project_id == key[1],
                    SqlProjectIdentity.id == key[2],
                    SqlProjectIdentity.active_session_id == active,
                )
                .values(active_session_id=None)
            )
            return cast(CursorResult[Any], changed).rowcount == 1

        return run_write_transaction(
            self._session_immediate, "release_project_identity_session", write
        )

    def set_active_session(
        self,
        project_id: str,
        identity_id: str,
        session_id: str | None,
        *,
        expected: object = _ANY_SESSION,
    ) -> bool:
        """Record the session now working as the identity (``None`` clears it).

        :param expected: The session the caller saw bound, ``None`` for none; when
            given, the write applies only if that's still the bound one.
        :returns: Whether the identity now has *session_id*; ``False`` without the
            identity, or when another session was bound since.
        """
        key = self._key(project_id, identity_id)
        active = self._session_ids.to_stored(session_id)
        if key is None or (session_id is not None and active is None):
            return False

        stored_expected = expected
        if expected is not _ANY_SESSION and expected is not None:
            if not isinstance(expected, str):
                return False
            stored_expected = self._session_ids.to_stored(expected)
            if stored_expected is None:
                return False

        def write(session: Session) -> bool:
            require_active_account(session, None)
            row = get_envelope_row(session, SqlProjectIdentity, key, with_for_update=True)
            if row is None:
                return False
            if expected is not _ANY_SESSION and row.active_session_id != stored_expected:
                return row.active_session_id == active
            row.active_session_id = active
            return True

        return run_write_transaction(
            self._session_immediate, "set_project_identity_session", write
        )

    def delete_identity(
        self,
        project_id: str,
        identity_id: str,
        *,
        actor_user_id: str | None,
        by_agent: bool = False,
    ) -> bool:
        """Delete a non-Lead identity and the settings that name it.
        The caller checks Manager access. Never an agent (*by_agent*), even for one
        an agent created.

        :returns: ``False`` when it was already gone.
        """
        key = self._key(project_id, identity_id)
        if key is None:
            return False

        def write(session: Session) -> bool:
            require_active_account(session, actor_user_id)
            project = _locked_project(session, key[1])
            _require_attributable(project, actor_user_id)
            if by_agent:
                raise OmnigentError(
                    "Only a Manager in person can delete an identity",
                    code=ErrorCode.FORBIDDEN,
                )
            row = get_envelope_row(session, SqlProjectIdentity, key)
            if row is None:
                return False
            if row.id == LEAD_IDENTITY_UUID:
                raise OmnigentError(
                    "The Lead can only be removed when its project is deleted",
                    code=ErrorCode.CONFLICT,
                )
            session.delete(row)
            _forget_identity(session, project, row.id)
            return True

        return run_write_transaction(self._session_immediate, "delete_project_identity", write)

    def delete_project_identities(self, project_id: str) -> int:
        """Delete all of a project's identities in batches of :data:`DELETE_BATCH`."""
        parsed = parse_id(project_id)
        if parsed is None:
            return 0
        project_id = parsed
        deleted = 0
        while True:

            def write(session: Session) -> int:
                return delete_project_identities_batch(session, project_id)

            batch = run_write_transaction(
                self._session_immediate, "delete_project_identities", write
            )
            deleted += batch
            if batch < DELETE_BATCH:
                return deleted

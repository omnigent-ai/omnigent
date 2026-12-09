"""A project's Factory settings: the ``factory`` namespace of ``projects.config``.

The namespace is server-owned. The project store keeps it across a client's config
replace and ignores a client-supplied value, so only Factory's stores write it. A write
changes only the keys it names and keeps the rest, including keys this version
doesn't know, so a newer server's settings survive an older one's write.

A project is a Factory project only when ``enabled`` is true and its reserved
Lead row exists.

Known settings are checked before they're stored, and those naming identities
(``router_identity``, ``reviewer_identity``, ``extra_reviewer_identities``,
``retired_roles``) against the identities
under the project row's lock. ``stages`` and the end stages' ``stage_outcomes`` change
only through :meth:`SqlAlchemyFactorySettingsStore.update_stages`, which also moves the
tickets of removed stages.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cached_property
from types import MappingProxyType
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import (
    SqlProject,
    SqlProjectIdentity,
    SqlProjectTicket,
    current_workspace_id,
)
from omnigent.db.envelope_rows import flush_envelope_rows, get_envelope_row
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.file_lifecycle import FILES_DELETING
from omnigent.factory.helper_limit import (
    MAX_CONCURRENT_HELPERS_SETTING,
    validate_max_concurrent_helpers,
)
from omnigent.factory.identity_store import (
    EXTRA_REVIEWERS_SETTING,
    IDENTITY_MAX_COUNT,
    LEAD_IDENTITY_UUID,
    RETIRE_REASON_MAX_CHARS,
    RETIRED_SETTING,
    REVIEWER_IDENTITY_MAX,
    REVIEWER_SETTING,
    ROUTER_SETTING,
    SqlAlchemyProjectIdentityStore,
    effective_router,
    extra_reviewer_identities,
    identity_ids,
    identity_key,
    insert_lead_if_missing,
    named_reviewers,
    normalize_extra_reviewers,
    retired_identities,
    reviewer_identities,
)
from omnigent.factory.redaction import log_stored_redactions, scan_text
from omnigent.factory.session_ids import UUID_SESSION_IDS, SessionIdCodec
from omnigent.factory.stages import (
    REVIEW_STAGE_SETTING,
    STAGE_EDIT_TICKET_MAX,
    STAGE_OUTCOMES_SETTING,
    STAGES_SETTING,
    Stages,
    project_stages,
    stage_change,
)
from omnigent.factory.ticket_store import (
    EventActor,
    lock_stage_tickets,
    move_locked_ticket,
    parse_id,
)
from omnigent.factory.work_rules import (
    WORK_RULES_SETTING,
    check_work_rules_change,
    validate_work_rules,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE
from omnigent.stores.project_store import FACTORY_CONFIG_KEY
from omnigent.stores.project_store.access import GRANTABLE_LEVELS
from omnigent.stores.project_store.sqlalchemy_store import (
    _CONFIG_MAX_SERIALIZED_LEN,
    decode_config,
    encode_config,
    project_entity,
)

# The Lead check reads only the supplied projects' primary keys.
LEAD_LOOKUP_MAX_EXECUTION_MS = 1000

#: Settings someone other than the owner may change, with the project level each needs:
#: EDIT or MANAGE, never more, so a Manager can change every one of them.
#: Every other key is owner-only, including keys this version doesn't know, so an older
#: server never lets others write a newer one's owner-only setting. The opt-in
#: (``enabled``), which creates the Lead that runs as the owner, is never listed here,
#: nor are settings that act as the owner (``landing``) or steer other projects' Leads
#: (``board_readers``).
NON_OWNER_SETTINGS: Mapping[str, int] = MappingProxyType(
    {
        STAGES_SETTING: LEVEL_EDIT,
        "mandate": LEVEL_MANAGE,
        ROUTER_SETTING: LEVEL_MANAGE,
        RETIRED_SETTING: LEVEL_MANAGE,
        MAX_CONCURRENT_HELPERS_SETTING: LEVEL_MANAGE,
    }
)
#: Setting naming the Space shown in the project's Home tab (owner-only).
HOME_SPACE_SETTING = "home_space_id"
#: The settings a write may name. Keys a newer server stored are kept, but only that
#: server writes them; ``stages`` changes through
#: :meth:`SqlAlchemyFactorySettingsStore.update_stages`.
SETTINGS_KEYS: frozenset[str] = frozenset(
    {
        "enabled",
        "mandate",
        "board_readers",
        "landing",
        HOME_SPACE_SETTING,
        WORK_RULES_SETTING,
        ROUTER_SETTING,
        REVIEWER_SETTING,
        EXTRA_REVIEWERS_SETTING,
        RETIRED_SETTING,
        REVIEW_STAGE_SETTING,
        MAX_CONCURRENT_HELPERS_SETTING,
    }
)
#: Largest mandate, in UTF-8 bytes.
PROJECT_MANDATE_MAX_BYTES = 32_000
#: Largest mandate as stored, JSON-escaped. Non-ASCII text escapes to up to six
#: characters per character, so this keeps a mandate from crowding the 64 KiB config;
#: with :data:`~omnigent.factory.stages.STAGES_MAX_STORED` both always fit.
PROJECT_MANDATE_MAX_STORED = 40_000
#: Most projects whose Lead may read one project's board.
MAX_BOARD_READERS = 20
AUTO_START_ROLES_SETTING = "auto_start_roles"
_PROJECT_ID = re.compile(r"^[0-9a-f]{32}$")
_STAGE_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
# Matches SpaceStore's SPACE_ID_PATTERN without importing session-plane stores.
_SPACE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def factory_settings(config: Mapping[str, Any]) -> dict[str, Any]:
    """The Factory settings in a project's *config*, or ``{}`` when it has none."""
    settings = config.get(FACTORY_CONFIG_KEY)
    return dict(settings) if isinstance(settings, dict) else {}


def auto_start_roles(settings: Mapping[str, Any]) -> frozenset[str]:
    """Return explicitly authorized roles, or none when the stored list is malformed."""
    if not isinstance(settings, Mapping):
        return frozenset()
    value = settings.get(AUTO_START_ROLES_SETTING)
    if (
        not isinstance(value, list)
        or len(value) > IDENTITY_MAX_COUNT + 1
        or not all(isinstance(entry, str) and _PROJECT_ID.fullmatch(entry) for entry in value)
    ):
        return frozenset()
    roles = frozenset(value)
    return roles if len(roles) == len(value) else frozenset()


@dataclass
class FactorySettingsSnapshot:
    """Settings for one project read, shared by callers for the life of a request."""

    project_id: str
    settings: dict[str, Any]
    identities: SqlAlchemyProjectIdentityStore

    @cached_property
    def _lead_exists(self) -> bool:
        return self.identities.identity_exists(self.project_id, LEAD_IDENTITY_UUID)


def factory_turned_on(snapshot: FactorySettingsSnapshot) -> bool:
    """Whether the owner enabled Factory, with one Lead lookup per settings snapshot.

    Older servers accept arbitrary config keys, so the JSON alone cannot establish
    owner opt-in. Disabled projects do not query identities.
    """
    return _enabled(snapshot.settings) and snapshot._lead_exists


def _enabled(settings: Mapping[str, Any]) -> bool:
    return settings.get("enabled") is True


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


def validate_mandate(value: object) -> str:
    """*value* as a mandate: text of at most :data:`PROJECT_MANDATE_MAX_BYTES` bytes,
    and :data:`PROJECT_MANDATE_MAX_STORED` characters once stored.

    :raises OmnigentError: ``INVALID_INPUT`` otherwise.
    """
    if not isinstance(value, str):
        raise _invalid("The mandate must be text")
    if len(value.encode()) > PROJECT_MANDATE_MAX_BYTES:
        raise _invalid(f"The mandate can be at most {PROJECT_MANDATE_MAX_BYTES} bytes")
    if len(json.dumps(value)) > PROJECT_MANDATE_MAX_STORED:
        raise _invalid("The mandate is too long to store; non-ASCII text takes more room")
    return value


def validate_board_readers(value: object, project_id: str) -> list[str]:
    """*value* as the projects whose Lead may read project *project_id*'s board.

    :raises OmnigentError: ``INVALID_INPUT`` unless it's a list of at most
        :data:`MAX_BOARD_READERS` distinct project ids other than *project_id*.
    """
    if not isinstance(value, list) or not all(
        isinstance(entry, str) and _PROJECT_ID.match(entry) for entry in value
    ):
        raise _invalid("board_readers must be a list of project ids")
    if len(set(value)) != len(value):
        raise _invalid("board_readers lists a project twice")
    if len(value) > MAX_BOARD_READERS:
        raise _invalid(f"At most {MAX_BOARD_READERS} projects may read a board")
    if project_id in value:
        raise _invalid("A project can't list itself in board_readers")
    return list(value)


def _retirement(value: object) -> dict[str, Any]:
    if not (
        isinstance(value, dict)
        and set(value) == {"retired_at", "reason"}
        and type(value["retired_at"]) is int
        and value["retired_at"] >= 0
        and isinstance(value["reason"], str)
        and len(value["reason"]) <= RETIRE_REASON_MAX_CHARS
    ):
        raise _invalid(
            "each retired identity needs retired_at and a reason of at most "
            f"{RETIRE_REASON_MAX_CHARS} characters"
        )
    return dict(value)


def validate_retired_roles(value: object) -> dict[str, dict[str, Any]]:
    """*value* as the project's retired identities, by identity id.

    :raises OmnigentError: ``INVALID_INPUT`` unless it maps at most
        :data:`~omnigent.factory.identity_store.IDENTITY_MAX_COUNT` identity ids to
        when and why each was retired.
    """
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and _PROJECT_ID.match(key) for key in value
    ):
        raise _invalid("retired_roles must map identity ids to their retirement")
    if len(value) > IDENTITY_MAX_COUNT:
        raise _invalid(f"At most {IDENTITY_MAX_COUNT} identities can be retired")
    return {key: _retirement(entry) for key, entry in value.items()}


def validate_reviewers(value: object) -> tuple[str, ...]:
    """*value* as the project's reviewers: one identity id, or a list of at most
    :data:`~omnigent.factory.identity_store.REVIEWER_IDENTITY_MAX` different ones.

    :raises OmnigentError: ``INVALID_INPUT`` otherwise.
    """
    named = named_reviewers(value)
    if named is None or not all(_PROJECT_ID.fullmatch(entry) for entry in named):
        raise _invalid(f"{REVIEWER_SETTING} must be an identity id or a list of them")
    if len(set(named)) != len(named):
        raise _invalid("The reviewers list the same identity twice")
    if len(named) > REVIEWER_IDENTITY_MAX:
        raise _invalid(f"A project can have at most {REVIEWER_IDENTITY_MAX} reviewers")
    return named


def _checked(key: str, value: object, project_id: str) -> object:
    """*value*, checked, for the known setting *key*; other keys are stored as given."""
    if key == "enabled" and not isinstance(value, bool):
        raise _invalid("enabled must be true or false")
    if key == "mandate":
        return validate_mandate(value)
    if key == WORK_RULES_SETTING:
        return validate_work_rules(value).document()
    if key == REVIEWER_SETTING:
        if not isinstance(value, str) or not _PROJECT_ID.fullmatch(value):
            raise _invalid(f"{REVIEWER_SETTING} must be an identity id")
    if key == "board_readers":
        return validate_board_readers(value, project_id)
    if key == REVIEW_STAGE_SETTING and not (isinstance(value, str) and _STAGE_ID.fullmatch(value)):
        raise _invalid("review_stage must be a stage id")
    if key == HOME_SPACE_SETTING and not (isinstance(value, str) and _SPACE_ID.fullmatch(value)):
        raise _invalid("home_space_id must be a space id")
    if key == MAX_CONCURRENT_HELPERS_SETTING:
        return validate_max_concurrent_helpers(value)
    return value


def _check_identity_settings(session: Session, project_id: str, settings: dict[str, Any]) -> None:
    """Refuse identity settings that aren't well formed, name no identity of the
    project, retire the Lead, or pick a retired identity as the router or a reviewer.
    The caller holds the project row's lock and has checked the actor may change them."""
    router = settings.get(ROUTER_SETTING)
    if router is not None and not (isinstance(router, str) and _PROJECT_ID.match(router)):
        raise _invalid(f"{ROUTER_SETTING} must be an identity id")
    stored = settings.get(REVIEWER_SETTING)
    if stored is not None:
        _checked(REVIEWER_SETTING, stored, project_id)
    extras = extra_reviewer_identities(settings)
    extra = settings.get(EXTRA_REVIEWERS_SETTING)
    # A first reviewer changed by an older server leaves harmless, stale extras.
    if extra is not None and not extras:
        settings.pop(EXTRA_REVIEWERS_SETTING)
    reviewers = ({stored} if stored is not None else set()) | set(extras)
    if RETIRED_SETTING in settings:
        settings[RETIRED_SETTING] = validate_retired_roles(settings[RETIRED_SETTING])
    present = set(identity_ids(session, project_id))
    for identity_id in extras:
        identity = get_envelope_row(
            session, SqlProjectIdentity, (current_workspace_id(), project_id, identity_id)
        )
        if identity is not None and identity.created_by_session_id is not None:
            raise _invalid("Extra reviewers must be identities created by a person")
    retired = retired_identities(settings)
    named = set(retired) | reviewers | ({router} if router else set())
    if named - present:
        raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
    if LEAD_IDENTITY_UUID in retired:
        raise _invalid("The Lead can't be retired")
    if router in retired:
        raise _invalid("A retired identity can't receive routed events")
    if reviewers & retired.keys():
        raise _invalid("A retired identity can't review changes")


def _require_allowed(
    row: SqlProject, keys: list[str], actor_user_id: str | None, actor_level: int | None
) -> None:
    """Refuse unless the actor owns the project or holds each key's level in it.

    The owner is the locked row's ``user_id``, never a level: a Manager holds MANAGE
    too, but can't change an owner-only key.
    """
    if row.user_id == actor_user_id:
        return
    # Without a user, nobody is attributable; on a single-user server the owner check
    # above already matched.
    if actor_user_id is None:
        raise OmnigentError(
            "Only a signed-in person can change these settings", code=ErrorCode.FORBIDDEN
        )
    owner_only = sorted(key for key in keys if key not in NON_OWNER_SETTINGS)
    if owner_only:
        raise OmnigentError(
            f"Only the project owner can change {', '.join(owner_only)}",
            code=ErrorCode.FORBIDDEN,
        )
    # Levels compare as ints; anything but READ, EDIT or MANAGE reaches no key.
    if (
        actor_level is None
        or actor_level not in GRANTABLE_LEVELS
        or not all(actor_level >= NON_OWNER_SETTINGS[key] for key in keys)
    ):
        raise OmnigentError(
            f"You don't have access to change {', '.join(sorted(keys))}",
            code=ErrorCode.FORBIDDEN,
        )


def _encode_within_room(config: dict[str, Any], saving: str, shorten: str) -> str | None:
    """*config* encoded, or a refusal that says how to make room for *saving*.

    :param shorten: What to shorten first, e.g. ``"the mandate"``.
    """
    try:
        return encode_config(config)
    except OmnigentError as exc:
        raise _invalid(
            f"Not enough room to save {saving}: shorten {shorten}, "
            "or delete an old retired identity"
        ) from exc


class SqlAlchemyFactorySettingsStore:
    """Reads and writes ``projects.config.factory`` on the shared Omnigent database.

    :param storage_location: SQLAlchemy database URI, e.g. ``"sqlite:///omnigent.db"``.
    :param session_ids: How the deployment's session ids are stored, for the events
        a stage edit records.
    """

    def __init__(
        self, storage_location: str, *, session_ids: SessionIdCodec = UUID_SESSION_IDS
    ) -> None:
        self._session_ids = session_ids
        self._identities = SqlAlchemyProjectIdentityStore(
            storage_location, session_ids=session_ids
        )
        self._session = make_named_managed_session_maker(
            get_or_create_engine(storage_location),
            query_name_prefix="omnigent.factory.project_settings",
            immediate=True,
        )
        self._read_session = make_named_managed_session_maker(
            get_or_create_engine(storage_location),
            query_name_prefix="omnigent.factory.project_settings",
        )

    def snapshot(self, project: Project) -> FactorySettingsSnapshot:
        """Capture a project's settings and memoize its opt-in check for this read."""
        return FactorySettingsSnapshot(
            project.id, factory_settings(project.config), self._identities
        )

    def projects_turned_on(self, projects: Mapping[str, Mapping[str, Any]]) -> set[str]:
        """Return opted-in project ids from stored configs with one Lead query at most.

        Projects without an explicit true ``enabled`` setting need no identity read.
        """
        candidates = [
            project_id
            for project_id, config in projects.items()
            if _enabled(factory_settings(config))
        ]
        if not candidates:
            return set()
        with self._read_session("select_projects_with_lead") as session:
            return set(
                session.scalars(
                    select(SqlProjectIdentity.project_id)
                    .prefix_with(
                        f"/*+ MAX_EXECUTION_TIME({LEAD_LOOKUP_MAX_EXECUTION_MS}) */",
                        dialect="mysql",
                    )
                    .prefix_with(
                        "/* queryName=omnigent.factory.project_settings."
                        "select_projects_with_lead */",
                        dialect="mysql",
                    )
                    .with_hint(SqlProjectIdentity, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                    .where(
                        SqlProjectIdentity.workspace_id == current_workspace_id(),
                        SqlProjectIdentity.project_id.in_(candidates),
                        SqlProjectIdentity.id == LEAD_IDENTITY_UUID,
                    )
                )
            )

    def update_session_defaults(
        self,
        project_id: str,
        *,
        actor_user_id: str | None,
        expected: Mapping[str, str | None],
        changes: Mapping[str, str | None],
        authorize: Callable[[Project, Session], None],
    ) -> tuple[Project, bool]:
        """Compare and set only model and effort under the project's write lock."""
        if set(changes) - {"model", "effort"}:
            raise _invalid("Only model and effort can change on this route")

        def write(session: Session) -> tuple[Project, bool]:
            require_active_account(session, actor_user_id)
            row = session.get(
                SqlProject, (current_workspace_id(), project_id), with_for_update=True
            )
            if row is None:
                raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
            project = project_entity(row)
            authorize(project, session)
            current = {key: project.config.get(key) for key in ("model", "effort")}
            if current != dict(expected):
                return project, False
            config = dict(project.config)
            for key, value in changes.items():
                if value is None:
                    config.pop(key, None)
                else:
                    config[key] = value
            encoded = encode_config(config)
            if row.config != encoded:
                row.config = encoded
                row.updated_at = now_epoch()
            return project_entity(row), True

        return run_write_transaction(self._session, "update_session_defaults", write)

    def update(
        self,
        project_id: str,
        *,
        actor_user_id: str | None,
        changes: Mapping[str, Any],
        actor_level: int | None = None,
        expected_config: Mapping[str, Any] | None = None,
    ) -> Project | None:
        """Merge *changes* into the project's Factory settings; a ``None`` value removes a key.

        The owner, the locked row's ``user_id`` and never a level, may change any key,
        so a Manager can't change an owner-only one. Anyone else needs *actor_level*,
        their level in the project as the caller resolved it, to reach each key's level
        in :data:`NON_OWNER_SETTINGS`; both are checked against the locked row. Turning
        ``enabled`` on also creates the project's Lead when it has none, in the same
        transaction, and authorizes its automatic starts. Other roles need explicit
        grants. The first enable discards settings accepted before owner opt-in;
        other settings writes require an existing Lead.

        :returns: The updated project, or ``None`` when it doesn't exist.
        :raises OmnigentError: ``FORBIDDEN`` for a change the actor may not make;
            ``INVALID_INPUT`` for a key outside :data:`SETTINGS_KEYS`, an invalid
            value, a ``stages`` change (use :meth:`update_stages`) or an oversized
            config.
        """
        parsed = parse_id(project_id)
        if parsed is None:
            return None
        project_id = parsed
        if STAGES_SETTING in changes:
            raise _invalid("Change stages with their own edit, which moves their tickets")
        unknown = sorted(set(changes) - SETTINGS_KEYS)
        if unknown:
            raise _invalid(f"Unknown Factory settings: {', '.join(unknown)}")
        checked = {
            key: None if value is None else _checked(key, value, project_id)
            for key, value in changes.items()
        }
        enabled = checked.get("enabled")

        def write(session: Session) -> Project | None:
            require_active_account(session, actor_user_id)
            row = session.get(
                SqlProject, (current_workspace_id(), project_id), with_for_update=True
            )
            if row is None:
                return None
            _require_allowed(row, list(checked), actor_user_id, actor_level)
            config = decode_config(row.config)
            if expected_config is not None and config != expected_config:
                raise OmnigentError(
                    "Project settings changed; reload and try again",
                    code=ErrorCode.CONFLICT,
                )
            settings = factory_settings(config)
            if settings.get(FILES_DELETING):
                raise OmnigentError(
                    "Project deletion is in progress; retry deletion before changing settings",
                    code=ErrorCode.CONFLICT,
                )
            lead = get_envelope_row(
                session,
                SqlProjectIdentity,
                (current_workspace_id(), project_id, LEAD_IDENTITY_UUID),
            )
            turning_on = enabled is True and (lead is None or settings.get("enabled") is not True)
            if lead is None:
                if enabled is not True:
                    raise OmnigentError(
                        "Turn Factory on for the project before changing its Factory settings.",
                        code=ErrorCode.CONFLICT,
                    )
                # Discard keys an older server could have accepted before owner opt-in.
                settings = {}
            if WORK_RULES_SETTING in checked:
                check_work_rules_change(settings, checked[WORK_RULES_SETTING])
            if EXTRA_REVIEWERS_SETTING not in checked:
                normalize_extra_reviewers(session, project_id, settings)
            for key, value in checked.items():
                if value is None:
                    settings.pop(key, None)
                else:
                    settings[key] = value
            if EXTRA_REVIEWERS_SETTING in checked and checked[EXTRA_REVIEWERS_SETTING] is not None:
                proposed = checked[EXTRA_REVIEWERS_SETTING]
                if not isinstance(proposed, dict) or not extra_reviewer_identities(settings):
                    raise _invalid(
                        "extra_reviewer_identities must name up to four distinct extra reviewers "
                        "bound to the first"
                    )
            if {
                ROUTER_SETTING,
                REVIEWER_SETTING,
                EXTRA_REVIEWERS_SETTING,
                RETIRED_SETTING,
            } & checked.keys():
                _check_identity_settings(session, project_id, settings)
            if turning_on:
                insert_lead_if_missing(session, project_id)
                present = set(identity_ids(session, project_id))
                grants = (auto_start_roles(settings) & present) | {LEAD_IDENTITY_UUID}
                if len(grants) > IDENTITY_MAX_COUNT + 1:
                    raise _invalid(
                        f"At most {IDENTITY_MAX_COUNT + 1} roles may start automatically"
                    )
                settings[AUTO_START_ROLES_SETTING] = sorted(grants)
            config[FACTORY_CONFIG_KEY] = settings
            encoded = (
                _encode_within_room(config, "the mandate", "it or the stages")
                if checked.get("mandate") is not None
                else encode_config(config)
            )
            if encoded != row.config:
                row.config = encoded
                row.updated_at = now_epoch()
            flush_envelope_rows(session)
            return project_entity(row)

        return run_write_transaction(self._session, "update_factory_settings", write)

    def set_role_auto_start(
        self,
        project_id: str,
        identity_id: str,
        *,
        actor_user_id: str | None,
        allowed: bool,
        source_session_id: str | None = None,
        actor_level: int | None = None,
        expected_session_id: str | None = None,
        archive_authorized: bool = False,
        skip_if_full: bool = False,
    ) -> Project | None:
        """Grant or revoke automatic starts under the project's lock.

        The caller verifies source-session authority and project access. Owners may
        grant any role in person, or a non-Lead role from a verified source session.
        An owner or Manager in person, or a verified session archive, may revoke
        only while the expected active binding still matches. Managers never grant
        automatic starts.
        A stale revocation returns the current project without changing its config.
        An optional grant may leave the config unchanged when it would exceed capacity.
        """
        parsed, identity = parse_id(project_id), identity_key(identity_id)
        if parsed is None:
            return None
        if identity is None:
            raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
        if not isinstance(allowed, bool):
            raise _invalid("Automatic role starts must be allowed or disallowed")
        if (
            source_session_id is not None
            and self._session_ids.to_stored(source_session_id) is None
        ):
            raise OmnigentError("A verified source session is required", code=ErrorCode.FORBIDDEN)
        expected = self._session_ids.to_stored(expected_session_id)
        if expected_session_id is not None and expected is None:
            raise _invalid("The expected session id is invalid")

        def write(session: Session) -> Project | None:
            require_active_account(session, actor_user_id)
            row = session.get(SqlProject, (current_workspace_id(), parsed), with_for_update=True)
            if row is None:
                return None
            owner = row.user_id == actor_user_id
            manager = (
                actor_user_id is not None
                and actor_level is not None
                and actor_level >= LEVEL_MANAGE
            )
            in_person = source_session_id is None
            if allowed:
                permitted = owner and (in_person or identity != LEAD_IDENTITY_UUID)
            else:
                permitted = in_person and (
                    owner or manager or (archive_authorized and expected is not None)
                )
            if not permitted:
                raise OmnigentError(
                    "You cannot change automatic starts for this role", code=ErrorCode.FORBIDDEN
                )
            config = decode_config(row.config)
            settings = factory_settings(config)
            if not allowed and identity not in auto_start_roles(settings):
                return project_entity(row)
            if settings.get(FILES_DELETING):
                raise OmnigentError(
                    "Project deletion is in progress; retry deletion before changing settings",
                    code=ErrorCode.CONFLICT,
                )
            role = get_envelope_row(
                session,
                SqlProjectIdentity,
                (current_workspace_id(), parsed, identity),
                with_for_update=True,
            )
            if role is None:
                if not allowed:
                    return project_entity(row)
                raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
            if not allowed and role.active_session_id != expected:
                return project_entity(row)
            present = set(identity_ids(session, parsed))
            grants = set(auto_start_roles(settings) & present)
            if allowed:
                grants.add(identity)
            else:
                grants.discard(identity)
            if len(grants) > IDENTITY_MAX_COUNT + 1:
                raise _invalid(f"At most {IDENTITY_MAX_COUNT + 1} roles may start automatically")
            settings[AUTO_START_ROLES_SETTING] = sorted(grants)
            config[FACTORY_CONFIG_KEY] = settings
            if (
                allowed
                and skip_if_full
                and len(json.dumps(config, separators=(",", ":"))) > _CONFIG_MAX_SERIALIZED_LEN
            ):
                return project_entity(row)
            encoded = encode_config(config)
            if encoded != row.config:
                row.config = encoded
                row.updated_at = now_epoch()
            flush_envelope_rows(session)
            return project_entity(row)

        return run_write_transaction(self._session, "set_factory_role_auto_start", write)

    def disable_for_cleanup(self, project_id: str, *, actor_user_id: str | None) -> Project | None:
        """Disable an owned project even when partial deletion already removed its Lead."""
        parsed = parse_id(project_id)
        if parsed is None:
            return None

        def write(session: Session) -> Project | None:
            require_active_account(session, actor_user_id)
            row = session.get(SqlProject, (current_workspace_id(), parsed), with_for_update=True)
            if row is None:
                return None
            _require_allowed(row, ["enabled"], actor_user_id, None)
            config = decode_config(row.config)
            settings = factory_settings(config)
            if settings.get("enabled") is True:
                config[FACTORY_CONFIG_KEY] = {**settings, "enabled": False}
                row.config = encode_config(config)
                row.updated_at = now_epoch()
            return project_entity(row)

        return run_write_transaction(self._session, "disable_factory_for_cleanup", write)

    def set_retired(
        self,
        project_id: str,
        identity_id: str,
        *,
        actor_user_id: str | None,
        retirement: Mapping[str, Any] | None,
        actor_level: int | None = None,
    ) -> Project | None:
        """Retire one identity with *retirement* (``retired_at`` and ``reason``), or
        restore it with ``None``. Requires Manager access; the one that receives routed
        events stays until another is chosen. A retired identity keeps its row, name
        and settings, counts toward the identity cap, and starts no sessions.

        :returns: The updated project, or ``None`` when it doesn't exist.
        :raises OmnigentError: ``FORBIDDEN`` below Manager access; ``NOT_FOUND``
            without the identity; ``INVALID_INPUT`` for the Lead, a bad value or a
            config with no room left; ``CONFLICT`` for the router or a reviewer.
        """
        parsed, identity = parse_id(project_id), parse_id(identity_id)
        if parsed is None:
            return None
        if identity is None:
            raise OmnigentError("Identity not found", code=ErrorCode.NOT_FOUND)
        project_id = parsed
        entry = dict(retirement) if retirement is not None else None

        def write(session: Session) -> Project | None:
            require_active_account(session, actor_user_id)
            row = session.get(
                SqlProject, (current_workspace_id(), project_id), with_for_update=True
            )
            if row is None:
                return None
            _require_allowed(row, [RETIRED_SETTING], actor_user_id, actor_level)
            config = decode_config(row.config)
            settings = factory_settings(config)
            normalize_extra_reviewers(session, project_id, settings)
            retired = retired_identities(settings)
            if entry is None:
                retired.pop(identity, None)
            elif identity not in retired:
                if identity == LEAD_IDENTITY_UUID:
                    raise _invalid("The Lead can't be retired")
                if effective_router(settings, identity_ids(session, project_id)) == identity:
                    raise OmnigentError(
                        "This identity receives the project's routed events; "
                        "choose another router first",
                        code=ErrorCode.CONFLICT,
                    )
                if identity in reviewer_identities(settings):
                    raise OmnigentError(
                        "This identity reviews the project's changes; "
                        "take it off the reviewers first",
                        code=ErrorCode.CONFLICT,
                    )
                retired[identity] = entry
            settings[RETIRED_SETTING] = retired
            if not retired:
                settings.pop(RETIRED_SETTING)
            _check_identity_settings(session, project_id, settings)
            config[FACTORY_CONFIG_KEY] = settings
            try:
                encoded = encode_config(config)
            except OmnigentError as exc:
                raise _invalid(
                    "Not enough room to record this retirement: shorten the reason or "
                    "delete an old retired identity"
                ) from exc
            if encoded != row.config:
                row.config = encoded
                row.updated_at = now_epoch()
            return project_entity(row)

        return run_write_transaction(self._session, "set_factory_identity_retired", write)

    def update_stages(
        self,
        project_id: str,
        *,
        actor: EventActor,
        document: object,
        moves: Mapping[str, str],
        actor_level: int | None = None,
    ) -> Stages | None:
        """Replace the project's stages with *document*, moving removed stages' tickets.

        Each key of *moves* is a removed stage and its value the remaining stage its
        tickets move to; a removed stage that still holds tickets must be listed. The
        moves, their ``updated`` events, the new document and its end stages' outcomes
        commit together, under the project row's lock, and at most
        :data:`STAGE_EDIT_TICKET_MAX` tickets move. End stages change only in an edit
        that sends ``outcome``, as :func:`~omnigent.factory.stages.stage_change`
        describes.
        The owner may edit stages; anyone else needs *actor_level* to satisfy the
        ``stages`` level in :data:`NON_OWNER_SETTINGS`, EDIT.

        :returns: The new stages, or ``None`` when the project doesn't exist.
        :raises OmnigentError: ``FORBIDDEN`` when the actor may not edit stages;
            ``INVALID_INPUT`` for an invalid document or move, a removed stage that
            holds tickets but has no move, an edit that moves too many tickets, or a
            config with no room left for the stages.
        """
        parsed = parse_id(project_id)
        if parsed is None:
            return None
        project_id = parsed

        found: list[dict[str, Any]] = []

        def write(session: Session) -> Stages | None:
            found.clear()
            require_active_account(session, actor.user_id)
            row = session.get(
                SqlProject, (current_workspace_id(), project_id), with_for_update=True
            )
            if row is None:
                return None
            _require_allowed(row, [STAGES_SETTING], actor.user_id, actor_level)
            config = decode_config(row.config)
            settings = factory_settings(config)
            before = project_stages(settings)
            change = stage_change(before, document, moves)
            if actor.session_id is not None:
                scanned = change.stages.view()
                for index, stage in enumerate(scanned["stages"]):
                    for field in ("name", "instructions"):
                        stage[field] = scan_text(stage[field], f"stage:{index}.{field}", found)
                # Recheck size limits after replacements, before moving any tickets.
                change = stage_change(before, scanned, moves)
            previous = {stage.id: stage for stage in before.stages}
            removed = sorted(previous.keys() - {stage.id for stage in change.stages.stages})
            moving: list[tuple[str, SqlProjectTicket]] = []
            for stage_id in removed:
                tickets = lock_stage_tickets(
                    session,
                    project_id,
                    stage_id,
                    limit=STAGE_EDIT_TICKET_MAX - len(moving) + 1,
                )
                if tickets and stage_id not in change.moves:
                    raise _invalid(
                        f"{previous[stage_id].name} holds tickets; "
                        "choose a remaining stage for them"
                    )
                moving += [(stage_id, ticket) for ticket in tickets]
                if len(moving) > STAGE_EDIT_TICKET_MAX:
                    raise _invalid(
                        f"This edit would move more than {STAGE_EDIT_TICKET_MAX} tickets; "
                        "move some of them first"
                    )
            for stage_id, ticket in moving:
                target = change.moves[stage_id]
                move_locked_ticket(
                    session,
                    ticket,
                    target.id,
                    latest_update=f"Moved to {target.name} (stage removed)",
                    payload={
                        "changes": {"stage_id": target.id},
                        "stage": target.snapshot(),
                        "previous_stage": previous[stage_id].snapshot(),
                        "reason": "stage_removed",
                    },
                    actor=actor,
                    session_ids=self._session_ids,
                )
            settings[STAGES_SETTING] = change.stages.document()
            # Outside the document, which an older server's format-1 reader must still parse.
            outcomes = change.stages.outcomes()
            if outcomes:
                settings[STAGE_OUTCOMES_SETTING] = outcomes
            else:
                settings.pop(STAGE_OUTCOMES_SETTING, None)
            config[FACTORY_CONFIG_KEY] = settings
            encoded = _encode_within_room(config, "these stages", "them or the mandate")
            if encoded != row.config:
                row.config = encoded
                row.updated_at = now_epoch()
            flush_envelope_rows(session)
            return change.stages

        stages = run_write_transaction(self._session, "update_factory_stages", write)
        if stages is not None:
            log_stored_redactions(project_id, found)
        return stages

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
through :meth:`SqlAlchemyFactorySettingsStore.update_stages`, which moves tickets of
removed stages. A template can also initialize stages on an empty, unconfigured board.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import cached_property
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import Session

if TYPE_CHECKING:
    from omnigent.factory.access import FactoryAuthority

from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import (
    SqlProject,
    SqlProjectIdentity,
    SqlProjectShare,
    SqlProjectTicket,
    SqlProjectTicketEvent,
    current_workspace_id,
)
from omnigent.db.envelope_rows import flush_envelope_rows, get_envelope_row, select_envelope_rows
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.config_template import ConfigTemplate, ImportPlan, TemplateRole, plan_import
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
    REVIEWER_CHOICE_OPEN_SETTING,
    REVIEWER_IDENTITY_MAX,
    REVIEWER_SETTING,
    ROUTER_SETTING,
    SqlAlchemyProjectIdentityStore,
    effective_router,
    extra_reviewer_identities,
    identity_ids,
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
    TicketEvent,
    flushed_event,
    lock_stage_tickets,
    move_locked_ticket,
    parse_id,
)
from omnigent.factory.work_rules import (
    WORK_RULES_SETTING,
    KindEdit,
    NewTicketKind,
    RoleWorkRulesEdit,
    WorkRules,
    default_work_rules,
    project_work_rules,
    store_work_rules,
    validate_work_rules,
    work_rules_fingerprint,
)
from omnigent.server.auth import LEVEL_EDIT, LEVEL_MANAGE
from omnigent.spaces.telemetry import note as _note_space_telemetry
from omnigent.spaces.telemetry import record_space_link as _record_space_link
from omnigent.stores.project_store import (
    APPROVAL_MEMBERSHIP,
    FACTORY_CONFIG_KEY,
    factory_config_enabled,
)
from omnigent.stores.project_store.access import GRANTABLE_LEVELS
from omnigent.stores.project_store.factory_seal import (
    PLAIN_SETTINGS_KEYS,
    SEALED_SETTINGS_KEY,
    open_factory_settings,
)
from omnigent.stores.project_store.sqlalchemy_store import (
    SealedConfigTooLargeError,
    SqlAlchemyProjectStore,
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
        WORK_RULES_SETTING: LEVEL_MANAGE,
        "mandate": LEVEL_MANAGE,
        ROUTER_SETTING: LEVEL_MANAGE,
        REVIEWER_SETTING: LEVEL_MANAGE,
        EXTRA_REVIEWERS_SETTING: LEVEL_MANAGE,
        REVIEWER_CHOICE_OPEN_SETTING: LEVEL_MANAGE,
        RETIRED_SETTING: LEVEL_MANAGE,
        MAX_CONCURRENT_HELPERS_SETTING: LEVEL_MANAGE,
    }
)
#: Setting naming the Space shown in the project's Home tab (owner-only).
HOME_SPACE_SETTING = "home_space_id"
#: The Space the project's Lead built for Home and offers the owner while none is linked
#: (owner-only; linking any Home clears it).
HOME_SPACE_SUGGESTION_SETTING = "home_space_suggestion_id"
#: Set once the owner hides the Home suggestion, so no later one shows (owner-only).
HOME_SPACE_SUGGESTION_DISMISSED_SETTING = "home_space_suggestion_dismissed"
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
        HOME_SPACE_SUGGESTION_SETTING,
        HOME_SPACE_SUGGESTION_DISMISSED_SETTING,
        WORK_RULES_SETTING,
        ROUTER_SETTING,
        REVIEWER_SETTING,
        EXTRA_REVIEWERS_SETTING,
        REVIEWER_CHOICE_OPEN_SETTING,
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
_PROJECT_ID = re.compile(r"^[0-9a-f]{32}$")
_STAGE_ID = re.compile(r"[a-z][a-z0-9_-]{0,63}")
# Matches SpaceStore's SPACE_ID_PATTERN without importing session-plane stores.
_SPACE_ID = re.compile(r"[a-z0-9][a-z0-9_-]{0,63}")


def factory_settings(config: Mapping[str, Any]) -> dict[str, Any]:
    """The Factory settings in a project's *config*, or ``{}`` when it has none.

    Opens the sealed part when there is one, which may cost a key call on a cold cache.
    """
    settings = config.get(FACTORY_CONFIG_KEY)
    return open_factory_settings(settings) if isinstance(settings, dict) else {}


def factory_enabled(config: Mapping[str, Any]) -> bool:
    """Whether the project's Factory settings turn Factory on. Never opens the seal."""
    return factory_config_enabled(config)


def project_config_view(
    config: Mapping[str, Any], *, open_settings: bool = True
) -> dict[str, Any]:
    """*config* for a response. With *open_settings* false, a sealed Factory part shows
    only its plain flags, so no key call is made for an owner whose Factory is off."""
    settings = config.get(FACTORY_CONFIG_KEY)
    if not isinstance(settings, dict):
        return dict(config)
    if open_settings or SEALED_SETTINGS_KEY not in settings:
        return {**config, FACTORY_CONFIG_KEY: factory_settings(config)}
    return {
        **config,
        FACTORY_CONFIG_KEY: {k: settings[k] for k in PLAIN_SETTINGS_KEYS if k in settings},
    }


def _changed(before: Mapping[str, Any], after: Mapping[str, Any]) -> bool:
    """Whether settings differ as stored JSON, where ``1`` and ``true`` are different values."""
    return json.dumps(before, sort_keys=True) != json.dumps(after, sort_keys=True)


def home_space_id_or_none(value: object) -> str | None:
    """*value* as the stored Home space ID, or ``None`` when unset or not a valid ID."""
    return value if isinstance(value, str) and _SPACE_ID.fullmatch(value) else None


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
        if isinstance(value, (KindEdit, RoleWorkRulesEdit)):
            return value
        return validate_work_rules(value, draft=True).document()
    if key == REVIEWER_CHOICE_OPEN_SETTING:
        # Only turning Factory on opens it; a change can only remove it.
        raise _invalid(f"{REVIEWER_CHOICE_OPEN_SETTING} can only be removed")
    if key == REVIEWER_SETTING:
        if not isinstance(value, str) or not _PROJECT_ID.fullmatch(value):
            raise _invalid(f"{REVIEWER_SETTING} must be an identity id")
    if key == "board_readers":
        return validate_board_readers(value, project_id)
    if key == REVIEW_STAGE_SETTING and not (isinstance(value, str) and _STAGE_ID.fullmatch(value)):
        raise _invalid("review_stage must be a stage id")
    if key in (HOME_SPACE_SETTING, HOME_SPACE_SUGGESTION_SETTING) and (
        home_space_id_or_none(value) is None
    ):
        raise _invalid(f"{key} must be a space id")
    if key == HOME_SPACE_SUGGESTION_DISMISSED_SETTING and value is not True:
        raise _invalid(f"{key} can only be set to true")
    if key == MAX_CONCURRENT_HELPERS_SETTING:
        return validate_max_concurrent_helpers(value)
    return value


def _member_levels(session: Session, project_id: str, members: set[str]) -> dict[str, int]:
    return {
        user: level
        for user, level in session.execute(
            select(SqlProjectShare.user_id, SqlProjectShare.level).where(
                SqlProjectShare.workspace_id == current_workspace_id(),
                SqlProjectShare.project_id == project_id,
                SqlProjectShare.user_id.in_(members),
                SqlProjectShare.level.in_([LEVEL_EDIT, LEVEL_MANAGE]),
            )
        )
        if user in members
    }


def _check_approvers(
    session: Session,
    row: SqlProject,
    config: dict[str, Any],
    settings: dict[str, Any],
    previous: dict[str, Any],
    uses_sql_sharing: Callable[[], bool],
) -> None:
    """Check new selections in one bounded read while membership changes are serialized."""
    from uuid import uuid4

    def selections(work: WorkRules) -> dict[str, set[str]]:
        return {rule.id: set(rule.approvers.members) for rule in work.approvals if rule.approvers}

    work = project_work_rules(settings)
    selected = selections(work) if isinstance(work, WorkRules) else {}
    if selected and not uses_sql_sharing():
        raise OmnigentError("Approval delegation is unavailable", code=ErrorCode.CONFLICT)
    if not selected:
        config.pop(APPROVAL_MEMBERSHIP, None)
        return
    before = project_work_rules(previous)
    old = selections(before) if isinstance(before, WorkRules) else {}
    revision = config.get(APPROVAL_MEMBERSHIP)
    if not old or not isinstance(revision, str) or not _PROJECT_ID.fullmatch(revision):
        config[APPROVAL_MEMBERSHIP] = uuid4().hex
    added = {user for key, users in selected.items() for user in users - old.get(key, set())}
    if added:
        eligible = _member_levels(session, row.id, added)
        if row.user_id in added or added - set(eligible):
            raise _invalid("Choose project members with Editor or Manager access")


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
        lead = f"Not enough room to save {saving}"
        raise _invalid(
            _room_refusal(
                exc, lead, shorten, f"{lead}: shorten {shorten}, or delete an old retired identity"
            )
        ) from exc


def _room_refusal(cause: OmnigentError, lead: str, shorten: str, plain: str) -> str:
    """*plain*, unless *cause* is a sealed-size refusal, which states its plain bytes."""
    if not isinstance(cause, SealedConfigTooLargeError):
        return plain
    return (
        f"{lead}: the settings are {cause.plain_length:,} bytes as plain text, over the "
        f"{cause.limit:,}-byte limit once encrypted. Shorten {shorten}, "
        "or delete an old retired identity."
    )


def _record_home_space_transition(
    *,
    previous_home: str | None,
    new_home: str | None,
    caller: Literal["viewer", "agent"],
) -> None:
    """Record audit attributes and OTel transition metric for a committed Home space write."""
    if new_home is None:
        action = "unlink"
        changed = previous_home is not None
    elif previous_home is None:
        action = "link"
        changed = True
    elif previous_home == new_home:
        action = "link"
        changed = False
    else:
        action = "replace"
        changed = True
    _note_space_telemetry(
        space_id=new_home if new_home is not None else previous_home,
        space_caller=caller,
        space_link_target="factory_project",
        space_link_action=action,
        space_link_changed=changed,
    )
    if changed:
        _record_space_link(target="factory_project", action=action, caller=caller)


@dataclass
class _TemplateState:
    row: SqlProject
    config: dict[str, Any]
    settings: dict[str, Any]
    lead: SqlProjectIdentity
    current: ConfigTemplate
    rules: WorkRules
    retired: set[str]


def _template_state(
    session: Session, project_id: str, actor_user_id: str | None, *, lock: bool
) -> _TemplateState:
    require_active_account(session, actor_user_id)
    workspace = current_workspace_id()
    row = session.get(SqlProject, (workspace, project_id), with_for_update=lock)
    if row is None or row.user_id != actor_user_id:
        raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
    config = decode_config(row.config)
    settings = factory_settings(config)
    if not _enabled(settings) or settings.get(FILES_DELETING):
        raise _invalid("An active Factory project is required.")
    identities = select_envelope_rows(
        session,
        select(SqlProjectIdentity)
        .where(
            SqlProjectIdentity.workspace_id == workspace,
            SqlProjectIdentity.project_id == project_id,
        )
        .order_by(SqlProjectIdentity.id)
        .limit(IDENTITY_MAX_COUNT + 2),
        SqlProjectIdentity,
    )
    lead = next((item for item in identities if item.id == LEAD_IDENTITY_UUID), None)
    if lead is None or len(identities) > IDENTITY_MAX_COUNT + 1:
        raise _invalid("Check the project team before transferring setup.")
    retired = retired_identities(settings)
    rules = project_work_rules(settings)
    if not isinstance(rules, WorkRules):
        raise _invalid("Repair invalid work rules before transferring setup.")
    current = ConfigTemplate(
        version=1,
        mandate=settings.get("mandate", ""),
        lead_charter=lead.instructions,
        roles=[
            TemplateRole(name=item.name, instructions=item.instructions)
            for item in identities
            if item is not lead and item.id not in retired
        ],
        kinds=[NewTicketKind(name=kind.name, start=kind.start) for kind in rules.kinds],
        stages=project_stages(settings).stages,
    )
    return _TemplateState(
        row,
        config,
        settings,
        lead,
        current,
        rules,
        {item.name.casefold() for item in identities if item.id in retired},
    )


def _template_plan(
    session: Session, state: _TemplateState, incoming: ConfigTemplate
) -> tuple[ImportPlan, dict[str, Any]]:
    has_tickets = (
        state.current.stages != incoming.stages
        and session.scalar(
            select(SqlProjectTicket.id)
            .where(
                SqlProjectTicket.workspace_id == current_workspace_id(),
                SqlProjectTicket.project_id == state.row.id,
            )
            .limit(1)
        )
        is not None
    )
    plan = plan_import(
        state.current,
        incoming,
        state.settings,
        state.rules,
        state.retired,
        has_tickets=has_tickets,
    )
    return plan, plan.preview(state.row.id, state.current, incoming, state.rules)


def _apply_template(
    session: Session,
    row: SqlProject,
    lead: SqlProjectIdentity,
    config: dict[str, Any],
    settings: dict[str, Any],
    incoming: ConfigTemplate,
    plan: ImportPlan,
) -> None:
    if not lead.instructions and incoming.lead_charter:
        lead.instructions = incoming.lead_charter
        lead.updated_at = now_epoch()
    for role in plan.roles:
        session.add(
            SqlProjectIdentity(
                project_id=row.id,
                id=uuid4().hex,
                name=role.name,
                instructions=role.instructions,
                created_at=now_epoch(),
            )
        )
    config[FACTORY_CONFIG_KEY] = settings
    row.config = _encode_within_room(config, "this setup", "the mandate or stages")
    row.updated_at = now_epoch()
    flush_envelope_rows(session)


def _fresh_settings() -> dict[str, Any]:
    return {REVIEWER_CHOICE_OPEN_SETTING: True}


def new_factory_template(
    incoming: ConfigTemplate,
) -> tuple[dict[str, Any], ImportPlan, dict[str, Any]]:
    """Preview against the same empty settings and Lead as a fresh opt-in."""
    settings = {**_fresh_settings(), "enabled": True}
    rules = default_work_rules()
    current = ConfigTemplate(
        version=1,
        mandate="",
        lead_charter="",
        roles=[],
        kinds=[],
        stages=project_stages(settings).stages,
    )
    plan = plan_import(current, incoming, settings, rules, set(), has_tickets=False)
    return settings, plan, plan.preview("new", current, incoming, rules)


class SqlAlchemyFactorySettingsStore:
    """Reads and writes ``projects.config.factory`` on the shared Omnigent database.

    :param storage_location: SQLAlchemy database URI, e.g. ``"sqlite:///omnigent.db"``.
    :param session_ids: How the deployment's session ids are stored, for the events
        a stage edit records.
    """

    def __init__(
        self,
        storage_location: str,
        *,
        session_ids: SessionIdCodec = UUID_SESSION_IDS,
        on_committed: Callable[[str], None] | None = None,
        uses_sql_sharing: Callable[[], bool] | None = None,
    ) -> None:
        self._storage_location = storage_location
        self._uses_sql_sharing = uses_sql_sharing or (lambda: False)
        self._session_ids = session_ids
        # Called with the project id after a settings write commits.
        self._on_committed = on_committed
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

    def _committed(self, project: Project | str | None) -> None:
        """Hint a committed settings write to *project* (or its id); runs no query."""
        if project is None or self._on_committed is None:
            return
        self._on_committed(project if isinstance(project, str) else project.id)

    def approver_levels(
        self, project_id: str, members: set[str], session: Session | None
    ) -> dict[str, int]:
        """Recheck at most one signer per rule, including changes by older writers."""
        if session is not None:
            return _member_levels(session, project_id, members)
        with self._read_session("approval_signers") as reader:
            return _member_levels(reader, project_id, members)

    def lead_exists(self, project_id: str) -> bool:
        """Whether the project has its Lead. Opens no Factory settings.

        Within one access check or trigger event, each project's Lead is read once.
        """
        from omnigent.server.session_sharing import session_policy_leads

        return project_id in session_policy_leads(
            self._storage_location,
            [project_id],
            lambda ids: {
                pid for pid in ids if self._identities.identity_exists(pid, LEAD_IDENTITY_UUID)
            },
        )

    def snapshot(self, project: Project) -> FactorySettingsSnapshot:
        """Capture a project's settings and memoize its opt-in check for this read."""
        return FactorySettingsSnapshot(
            project.id, factory_settings(project.config), self._identities
        )

    def projects_turned_on(self, projects: Mapping[str, Mapping[str, Any]]) -> set[str]:
        """Return opted-in project ids from stored configs with one Lead query at most.

        Projects without an explicit true ``enabled`` setting need no identity read, nor do
        ones whose Lead this access check or trigger event already read.
        """
        from omnigent.server.session_sharing import session_policy_leads

        candidates = [
            project_id for project_id, config in projects.items() if factory_enabled(config)
        ]
        if not candidates:
            return set()
        return session_policy_leads(self._storage_location, candidates, self._projects_with_lead)

    def _projects_with_lead(self, candidates: list[str]) -> set[str]:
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

    def create_from_template(
        self,
        project_store: SqlAlchemyProjectStore,
        name: str,
        user_id: str | None,
        config: dict[str, Any],
        incoming: ConfigTemplate,
        revision: str,
    ) -> Project:
        """Commit the new project, Lead and team in one transaction."""
        project_id = uuid4().hex
        settings, plan, preview = new_factory_template(incoming)
        if plan.conflicts or revision != preview["revision"]:
            raise OmnigentError(
                "Preview the template again before creating.", code=ErrorCode.CONFLICT
            )

        def write(session: Session) -> Project:
            row = project_store.insert_project(session, project_id, name, user_id, config)
            lead = insert_lead_if_missing(session, row.id)
            _apply_template(
                session, row, lead, decode_config(row.config), settings, incoming, plan
            )
            return project_entity(row)

        return run_write_transaction(self._session, "create_from_template", write)

    def read_config_template(
        self,
        project_id: str,
        actor_user_id: str | None,
        incoming: ConfigTemplate | None = None,
    ) -> dict[str, Any]:
        """Export a portable snapshot or compute a preview without making changes."""
        with self._read_session("read_config_template") as session:
            state = _template_state(session, project_id, actor_user_id, lock=False)
            if incoming is None:
                state.current.check()
                return state.current.model_dump(mode="json")
            return _template_plan(session, state, incoming)[1]

    def import_config_template(
        self,
        project_id: str,
        actor_user_id: str | None,
        incoming: ConfigTemplate,
        revision: str,
    ) -> tuple[dict[str, Any], Project | None]:
        """Recompute a confirmed preview under the same lock as role and settings edits."""

        def write(session: Session) -> tuple[dict[str, Any], Project | None]:
            state = _template_state(session, project_id, actor_user_id, lock=True)
            plan, preview = _template_plan(session, state, incoming)
            lead, row = state.lead, state.row
            if plan.conflicts or revision != preview["revision"]:
                raise OmnigentError(
                    "Setup changed or conflicts remain. Preview again.", code=ErrorCode.CONFLICT
                )
            if not plan.changes:
                return preview, None

            _apply_template(session, row, lead, state.config, state.settings, incoming, plan)
            return preview, project_entity(row)

        result, project = run_write_transaction(self._session, "import_config_template", write)
        self._committed(project)
        return result, project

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
            encoded = encode_config(config, seal=False)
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
        expected_config: Mapping[str, Any] | str | None = None,
        expected_home_space_id: str | None = None,
        require_no_home_space: bool = False,
        authorize: Callable[[Project, Session], None] | None = None,
        home_space_caller: Literal["viewer", "agent"] = "viewer",
    ) -> Project | None:
        """Merge *changes* into the project's Factory settings; a ``None`` value removes a key.

        The owner, the locked row's ``user_id`` and never a level, may change any key,
        so a Manager can't change an owner-only one. Anyone else needs *actor_level*,
        their level in the project as the caller resolved it, to reach each key's level
        in :data:`NON_OWNER_SETTINGS`; both are checked against the locked row. An
        *authorize* callback may recheck live access on the locked write connection.
        Turning ``enabled`` on also creates the project's Lead when it has none, in the
        same transaction. The first enable discards settings accepted before owner
        opt-in; other settings writes require an existing Lead.

        :param expected_config: The full project config for opt-in, or the quoted work rules
            ETag for a registry edit. Both are checked under the project lock.
        :param expected_home_space_id: If given, unlink only this Home space under the lock.
        :param require_no_home_space: Link only if no Home space is set under the lock.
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
        # A hidden suggestion stays hidden: clearing it with null is refused like false.
        if changes.get(HOME_SPACE_SUGGESTION_DISMISSED_SETTING, True) is not True:
            raise _invalid(f"{HOME_SPACE_SUGGESTION_DISMISSED_SETTING} can only be set to true")
        checked = {
            key: None if value is None else _checked(key, value, project_id)
            for key, value in changes.items()
        }
        if expected_home_space_id is not None and (
            home_space_id_or_none(expected_home_space_id) is None
            or HOME_SPACE_SETTING not in checked
            or checked[HOME_SPACE_SETTING] is not None
        ):
            raise _invalid("expected_home_space_id requires unlinking a valid Home space id")
        if require_no_home_space and checked.get(HOME_SPACE_SETTING) is None:
            raise _invalid("require_no_home_space requires linking a Home space")
        enabled = checked.get("enabled")
        home_transition: tuple[str | None, str | None] | None = None

        def write(session: Session) -> Project | None:
            nonlocal home_transition
            home_transition = None
            require_active_account(session, actor_user_id)
            row = session.get(
                SqlProject, (current_workspace_id(), project_id), with_for_update=True
            )
            if row is None:
                return None
            _require_allowed(row, list(checked), actor_user_id, actor_level)
            if authorize is not None:
                authorize(project_entity(row), session)
            config = decode_config(row.config)
            if isinstance(expected_config, Mapping) and config != expected_config:
                raise OmnigentError(
                    "Project settings changed; reload and try again",
                    code=ErrorCode.CONFLICT,
                )
            settings = factory_settings(config)
            if expected_home_space_id is not None or require_no_home_space:
                current = home_space_id_or_none(settings.get(HOME_SPACE_SETTING))
                if current != expected_home_space_id:
                    raise OmnigentError(
                        "The Home space changed.",
                        code=ErrorCode.CONFLICT,
                        details={"home_space_id": current},
                    )
            if (
                isinstance(expected_config, str)
                and f'"{work_rules_fingerprint(settings)}"' != expected_config
            ):
                raise OmnigentError(
                    "Work rules changed elsewhere. Reload before saving.",
                    code=ErrorCode.CONFLICT,
                )
            unchanged = dict(settings)
            previous_membership = config.get(APPROVAL_MEMBERSHIP)
            proposed = checked.get("board_readers")
            if isinstance(proposed, list) and proposed:
                added = set(proposed) - set(settings.get("board_readers") or [])
                if added:
                    # Only the caller's own projects are checked: another owner's can't be
                    # inspected here, and the read side grants a plain project nothing.
                    readers = session.scalars(
                        select(SqlProject).where(
                            SqlProject.workspace_id == current_workspace_id(),
                            SqlProject.id.in_(added),
                            SqlProject.user_id == actor_user_id,
                        )
                    )
                    for reader in readers:
                        if not factory_enabled(decode_config(reader.config)):
                            raise _invalid(
                                f"{reader.name} isn't a Factory project, "
                                "so it has no Lead to read this board"
                            )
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
            if lead is None:
                if enabled is not True:
                    raise OmnigentError(
                        "Turn Factory on for the project before changing its Factory settings.",
                        code=ErrorCode.CONFLICT,
                    )
                # Discard keys an older server could have accepted before owner opt-in.
                # A project set up from here may have the Lead choose its first reviewers.
                settings = _fresh_settings()
            if EXTRA_REVIEWERS_SETTING not in checked:
                normalize_extra_reviewers(session, project_id, settings)
            previous_home = (
                home_space_id_or_none(settings.get(HOME_SPACE_SETTING))
                if HOME_SPACE_SETTING in checked
                else None
            )
            for key, value in checked.items():
                if key == WORK_RULES_SETTING:
                    if (
                        isinstance(value, (KindEdit, RoleWorkRulesEdit))
                        or (isinstance(value, dict) and value["format"] == 3)
                    ) and not isinstance(expected_config, str):
                        raise OmnigentError(
                            "Reload work rules before saving", code=ErrorCode.CONFLICT
                        )
                    store_work_rules(settings, value, owner=row.user_id == actor_user_id)
                    if not isinstance(value, KindEdit):
                        _check_approvers(
                            session,
                            row,
                            config,
                            settings,
                            unchanged,
                            self._uses_sql_sharing,
                        )
                    continue
                if value is None:
                    settings.pop(key, None)
                else:
                    settings[key] = value
            if HOME_SPACE_SETTING in checked:
                home_transition = (
                    previous_home,
                    home_space_id_or_none(settings.get(HOME_SPACE_SETTING)),
                )
            if checked.get(HOME_SPACE_SETTING) is not None:
                # A linked Home answers the suggestion, so unlinking later doesn't revive it.
                settings.pop(HOME_SPACE_SUGGESTION_SETTING, None)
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
            if _changed(unchanged, settings) or previous_membership != config.get(
                APPROVAL_MEMBERSHIP
            ):
                config[FACTORY_CONFIG_KEY] = settings
                encoded = (
                    _encode_within_room(config, "the mandate", "it or the stages")
                    if checked.get("mandate") is not None
                    else encode_config(config)
                )
                if encoded != row.config:
                    row.config = encoded
                    row.updated_at = now_epoch()
            if enabled:
                insert_lead_if_missing(session, project_id)
            flush_envelope_rows(session)
            return project_entity(row)

        project = run_write_transaction(self._session, "update_factory_settings", write)
        self._committed(project)
        if project is not None and home_transition is not None:
            _record_home_space_transition(
                previous_home=home_transition[0],
                new_home=home_transition[1],
                caller=home_space_caller,
            )
        return project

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
            # Flip the plain flag on the stored form, so cleanup needs no key call.
            if factory_enabled(config):
                config[FACTORY_CONFIG_KEY] = {**config[FACTORY_CONFIG_KEY], "enabled": False}
                row.config = encode_config(config, seal=False, enforce_limit=False)
                row.updated_at = now_epoch()
            return project_entity(row)

        project = run_write_transaction(self._session, "disable_factory_for_cleanup", write)
        self._committed(project)
        return project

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
            unchanged = dict(settings)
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
            if _changed(unchanged, settings):
                config[FACTORY_CONFIG_KEY] = settings
                try:
                    encoded = encode_config(config)
                except OmnigentError as exc:
                    lead = "Not enough room to record this retirement"
                    plain = f"{lead}: shorten the reason or delete an old retired identity"
                    raise _invalid(_room_refusal(exc, lead, "the reason", plain)) from exc
                if encoded != row.config:
                    row.config = encoded
                    row.updated_at = now_epoch()
            return project_entity(row)

        project = run_write_transaction(self._session, "set_factory_identity_retired", write)
        self._committed(project)
        return project

    def update_stages(
        self,
        project_id: str,
        *,
        actor: EventActor,
        document: object,
        moves: Mapping[str, str],
        actor_level: int | None = None,
        authority: FactoryAuthority | None = None,
        recorded: list[TicketEvent] | None = None,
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

        *recorded*, when given, receives the ``updated`` events of the committed moves.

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
        writer = authority.user_id if authority is not None else actor.user_id

        def write(session: Session) -> Stages | None:
            # A retried transaction starts over.
            moved_rows: list[SqlProjectTicketEvent] = []
            found.clear()
            require_active_account(session, writer)
            row = session.get(
                SqlProject, (current_workspace_id(), project_id), with_for_update=True
            )
            if row is None:
                return None
            _require_allowed(row, [STAGES_SETTING], writer, actor_level)
            config = decode_config(row.config)
            settings = factory_settings(config)
            unchanged = dict(settings)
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
            rules = project_work_rules(settings)
            if isinstance(rules, WorkRules):
                unavailable = set(previous) - {
                    stage.id for stage in change.stages.stages if not stage.is_complete
                }
                affected = [
                    rule.name
                    for rule in rules.approvals
                    if any(unavailable.intersection(condition.stages) for condition in rule.when)
                ]
                if affected:
                    raise _invalid(
                        "Remove this stage from these approvals first: " + ", ".join(affected)
                    )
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
                moved_row = move_locked_ticket(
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
                if moved_row is not None:
                    moved_rows.append(moved_row)
            settings[STAGES_SETTING] = change.stages.document()
            # Outside the document, which an older server's format-1 reader must still parse.
            outcomes = change.stages.outcomes()
            if outcomes:
                settings[STAGE_OUTCOMES_SETTING] = outcomes
            else:
                settings.pop(STAGE_OUTCOMES_SETTING, None)
            if _changed(unchanged, settings):
                config[FACTORY_CONFIG_KEY] = settings
                encoded = _encode_within_room(config, "these stages", "them or the mandate")
                if encoded != row.config:
                    row.config = encoded
                    row.updated_at = now_epoch()
            flush_envelope_rows(session)
            # The flush gives each new event its workspace, which the push's checks need.
            committed_events[:] = [flushed_event(row, self._session_ids) for row in moved_rows]
            return change.stages

        committed_events: list[TicketEvent] = []
        stages = run_write_transaction(self._session, "update_factory_stages", write)
        if stages is not None:
            self._committed(project_id)
        if recorded is not None:
            recorded.extend(committed_events)
        if stages is not None:
            log_stored_redactions(project_id, found)
        return stages

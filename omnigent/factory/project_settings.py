"""A project's Factory settings: the ``factory`` namespace of ``projects.config``.

The namespace is server-owned. The project store keeps it across a client's config
replace and ignores a client-supplied value, so only this module writes it. A write
changes only the keys it names and keeps the rest, including keys this version
doesn't know, so a newer server's settings survive an older one's write.

A project is a Factory project only when ``enabled`` is true and its reserved
Lead row exists. Callers share one settings snapshot for each project read.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from functools import cached_property
from typing import Any

from sqlalchemy import select
from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import SqlProject, SqlProjectIdentity, current_workspace_id
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identity_store import (
    LEAD_IDENTITY_UUID,
    SqlAlchemyProjectIdentityStore,
    insert_lead_if_missing,
    parse_id,
)
from omnigent.stores.project_store import FACTORY_CONFIG_KEY
from omnigent.stores.project_store.sqlalchemy_store import (
    decode_config,
    encode_config,
    project_entity,
)

#: Settings someone other than the owner may change, given access the caller checked.
#: Every other key is owner-only, including keys this version doesn't know, so an older
#: server never lets others write a newer one's owner-only setting. The opt-in
#: (``enabled``), which creates the Lead that runs as the owner, is never listed here.
NON_OWNER_SETTINGS: frozenset[str] = frozenset()


def factory_settings(config: Mapping[str, Any]) -> dict[str, Any]:
    """The Factory settings in a project's *config*, or ``{}`` when it has none."""
    settings = config.get(FACTORY_CONFIG_KEY)
    return dict(settings) if isinstance(settings, dict) else {}


@dataclass
class FactorySettingsSnapshot:
    """Settings for one project read, shared by callers for the life of a request."""

    project_id: str
    settings: dict[str, Any]
    identities: SqlAlchemyProjectIdentityStore

    @cached_property
    def _lead_exists(self) -> bool:
        return self.identities.get_identity(self.project_id, LEAD_IDENTITY_UUID) is not None


def factory_turned_on(snapshot: FactorySettingsSnapshot) -> bool:
    """Whether the owner enabled Factory, with one Lead lookup per settings snapshot.

    Older servers accept arbitrary config keys, so the JSON alone cannot establish
    owner opt-in. Disabled projects do not query identities.
    """
    return _enabled(snapshot.settings) and snapshot._lead_exists


def _enabled(settings: Mapping[str, Any]) -> bool:
    return settings.get("enabled") is True


class SqlAlchemyFactorySettingsStore:
    """Reads and writes ``projects.config.factory`` on the shared Omnigent database.

    :param storage_location: SQLAlchemy database URI, e.g. ``"sqlite:///omnigent.db"``.
    """

    def __init__(self, storage_location: str) -> None:
        self._identities = SqlAlchemyProjectIdentityStore(storage_location)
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
                    select(SqlProjectIdentity.project_id).where(
                        SqlProjectIdentity.workspace_id == current_workspace_id(),
                        SqlProjectIdentity.project_id.in_(candidates),
                        SqlProjectIdentity.id == LEAD_IDENTITY_UUID,
                    )
                )
            )

    def update(
        self, project_id: str, *, actor_user_id: str | None, changes: Mapping[str, Any]
    ) -> Project | None:
        """Merge *changes* into the project's Factory settings; a ``None`` value removes a key.

        Only the project's owner may change a key outside :data:`NON_OWNER_SETTINGS`,
        checked against the locked row's ``user_id``, never a level, so a Manager can't;
        callers check the actor's access to the rest.
        Turning ``enabled`` on also creates the project's Lead when it has none, in the
        same transaction. Without a Lead, this first enable replaces the namespace
        with the supplied keys, discarding settings accepted by an older server.
        Other settings writes require an existing Lead.

        :returns: The updated project, or ``None`` when it doesn't exist.
        :raises OmnigentError: ``FORBIDDEN`` for an owner-only setting changed by anyone
            else; ``INVALID_INPUT`` for a non-boolean ``enabled`` or an oversized config;
            ``CONFLICT`` for a settings write before the first enable.
        """
        enabled = changes.get("enabled")
        if enabled is not None and not isinstance(enabled, bool):
            raise OmnigentError("enabled must be true or false", code=ErrorCode.INVALID_INPUT)
        parsed = parse_id(project_id)
        if parsed is None:
            return None
        project_id = parsed
        owner_only = sorted(set(changes) - NON_OWNER_SETTINGS)

        def write(session: Session) -> Project | None:
            require_active_account(session, actor_user_id)
            row = session.get(
                SqlProject, (current_workspace_id(), project_id), with_for_update=True
            )
            if row is None:
                return None
            if owner_only and row.user_id != actor_user_id:
                raise OmnigentError(
                    f"Only the project owner can change {', '.join(owner_only)}",
                    code=ErrorCode.FORBIDDEN,
                )
            config = decode_config(row.config)
            settings = factory_settings(config)
            lead = session.get(
                SqlProjectIdentity, (current_workspace_id(), project_id, LEAD_IDENTITY_UUID)
            )
            if lead is None:
                if enabled is not True:
                    raise OmnigentError(
                        "Turn Factory on for the project before changing its Factory settings.",
                        code=ErrorCode.CONFLICT,
                    )
                # Discard keys an older server could have accepted before owner opt-in.
                settings = {}
            for key, value in changes.items():
                if value is None:
                    settings.pop(key, None)
                else:
                    settings[key] = value
            config[FACTORY_CONFIG_KEY] = settings
            encoded = encode_config(config)
            if encoded != row.config:
                row.config = encoded
                row.updated_at = now_epoch()
            if enabled:
                insert_lead_if_missing(session, project_id)
            session.flush()
            return project_entity(row)

        return run_write_transaction(self._session, "update_factory_settings", write)

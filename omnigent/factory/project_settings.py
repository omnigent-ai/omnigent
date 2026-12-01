"""A project's Factory settings: the ``factory`` namespace of ``projects.config``.

The namespace is server-owned. The project store keeps it across a client's config
replace and ignores a client-supplied value, so only this module writes it. A write
changes only the keys it names and keeps the rest, including keys this version
doesn't know, so a newer server's settings survive an older one's write.

A project is a Factory project only once its owner turns ``enabled`` on.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from sqlalchemy.orm import Session

from omnigent.db.account_authority import require_active_account
from omnigent.db.db_models import SqlProject, current_workspace_id
from omnigent.db.utils import (
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.entities import Project
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.factory.identity_store import insert_lead_if_missing, parse_id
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


def factory_turned_on(config: Mapping[str, Any]) -> bool:
    """Whether the project with this *config* has turned Factory on."""
    return factory_settings(config).get("enabled") is True


class SqlAlchemyFactorySettingsStore:
    """Reads and writes ``projects.config.factory`` on the shared Omnigent database.

    :param storage_location: SQLAlchemy database URI, e.g. ``"sqlite:///omnigent.db"``.
    """

    def __init__(self, storage_location: str) -> None:
        self._session = make_named_managed_session_maker(
            get_or_create_engine(storage_location),
            query_name_prefix="omnigent.factory.project_settings",
            immediate=True,
        )

    def update(
        self, project_id: str, *, actor_user_id: str | None, changes: Mapping[str, Any]
    ) -> Project | None:
        """Merge *changes* into the project's Factory settings; a ``None`` value removes a key.

        Only the project's owner may change a key outside :data:`NON_OWNER_SETTINGS`,
        checked against the locked row's ``user_id``, never a level, so a Manager can't;
        callers check the actor's access to the rest.
        Turning ``enabled`` on also creates the project's Lead when it has none, in the
        same transaction.

        :returns: The updated project, or ``None`` when it doesn't exist.
        :raises OmnigentError: ``FORBIDDEN`` for an owner-only setting changed by anyone
            else; ``INVALID_INPUT`` for a non-boolean ``enabled`` or an oversized config.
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
            was_on = settings.get("enabled") is True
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
            if enabled and not was_on:
                insert_lead_if_missing(session, project_id)
            session.flush()
            return project_entity(row)

        return run_write_transaction(self._session, "update_factory_settings", write)

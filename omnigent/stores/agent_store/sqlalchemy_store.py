"""SQLAlchemy-backed agent store."""

from __future__ import annotations

import builtins
from typing import cast

from sqlalchemy import CursorResult, and_, asc, case, desc, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from omnigent.db.converters import sql_agent_to_entity
from omnigent.db.db_models import (
    SqlAgent,
    SqlConversation,
    current_workspace_id,
)
from omnigent.db.enum_codecs import encode_agent_kind
from omnigent.db.keyset import keyset_after
from omnigent.db.utils import (
    get_or_create_conversation_engine,
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    run_write_transaction,
)
from omnigent.entities import Agent, PagedList
from omnigent.errors import StaleCursorError
from omnigent.stores.agent_store import _UNSET, AgentStore, is_original_agent

# ponytail: fixed read cap per "my agents" call. A user with more fork/switch
# copies than this newer than an original sees that original only on a later
# page; upgrade path is a column marking copies.
_USER_AGENT_READ_CAP = 50


def _is_original(row: SqlAgent) -> bool:
    """Whether the row's bundle is stored under its own id (not a fork/switch copy)."""
    return is_original_agent(row.id, row.bundle_location)


class SqlAlchemyAgentStore(AgentStore):
    """
    SQLAlchemy-backed implementation of :class:`AgentStore`.

    Persists agents in a relational database via SQLAlchemy ORM.
    """

    def __init__(
        self, storage_location: str, conversation_storage_location: str | None = None
    ) -> None:
        """
        Initialize the SQLAlchemy agent store.

        Creates or reuses a SQLAlchemy engine and session factory
        for the given database URI.

        :param storage_location: SQLAlchemy database URI for the Omnigent DB,
            e.g. ``"sqlite:///agents.db"`` or
            ``"postgresql://<user>:<password>@host/db"``.
        :param conversation_storage_location: Optional URI for the Agent
            Platform DB. The ``conversations`` table lives there, and
            resolving a session-scoped agent's ``session_id`` requires a
            reverse lookup on ``conversations.agent_id``. Defaults to
            ``storage_location`` when ``None`` (single-DB mode).
        """
        super().__init__(storage_location)
        self.conversation_storage_location = conversation_storage_location
        self._engine = get_or_create_engine(storage_location)
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.agent_store",
        )
        self._session_immediate = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.agent_store",
            immediate=True,
        )
        conv_uri = conversation_storage_location or storage_location
        self._conv_engine = (
            self._engine
            if conv_uri == storage_location
            else get_or_create_conversation_engine(conv_uri)
        )
        self._conv_session = make_named_managed_session_maker(
            self._conv_engine,
            query_name_prefix="omnigent.agent_store",
        )

    def _session_id_for_agent(self, agent_id: str) -> str | None:
        """
        Resolve a session-scoped agent to a conversation in its spawn tree.

        The returned id backs the owning-session authorization in
        ``validate_session_agent``: the caller must have READ on the agent's
        session, so no one can run another user's private agent by guessing its
        raw id. Access is resolved at the spawn-tree ROOT —
        ``check_session_access`` walks ``parent_conversation_id`` up to the root
        and grants on the root's ACL — so any conversation in the tree
        authorizes identically.

        A single bounded query: an unordered ``LIMIT 1``. Named
        ``sys_session_send`` children share their tree's root, but forks of the
        owner's sessions share the agent row too, so several roots can use it and
        this returns any one of them. ``validate_session_agent`` therefore accepts
        READ on any root using the agent (``list_session_roots_for_agent``).
        ``conversations`` lives on the AP DB, so this runs on the conversation
        engine.

        This lookup is NOT used to authorize agent-code mutation: a legacy
        (``created_by`` NULL) agent may be referenced by several unrelated roots
        after reuse, so agent mutation gates on ``created_by`` and admin status
        only (see ``require_agent_owner``), never on this reverse lookup.

        :param agent_id: Agent identifier, e.g. ``"ag_abc123"``.
        :returns: The agent's spawn-tree root conversation id, or ``None`` when
            no conversation points at this agent.
        """
        with self._conv_session("select_session_id_for_agent") as conv_sess:
            return conv_sess.execute(
                select(SqlConversation.root_conversation_id)
                .where(
                    SqlConversation.workspace_id == current_workspace_id(),
                    SqlConversation.agent_id == agent_id,
                )
                .limit(1)
            ).scalar_one_or_none()

    def create(
        self,
        agent_id: str,
        name: str,
        bundle_location: str,
        description: str | None = None,
    ) -> Agent:
        """
        Register a new template agent in the database.

        :param agent_id: Pre-generated unique agent identifier,
            e.g. ``"ag_0f1a2b3c..."``.
        :param name: Human-readable agent name. Must be unique,
            e.g. ``"code-assistant"``.
        :param bundle_location: Artifact store key for the bundle,
            e.g. ``"ag_abc123/a1b2c3d4e5f6..."``.
        :param description: Optional free-text description.
        :returns: The newly created :class:`Agent`.
        """
        created_at = now_epoch()

        def write(session: Session) -> Agent:
            # Template names are unique within a workspace. This can't be a
            # partial unique index (MySQL has none), so enforce it here.
            conflict = session.execute(
                select(SqlAgent.id).where(
                    SqlAgent.workspace_id == current_workspace_id(),
                    SqlAgent.name == name,
                    SqlAgent.kind == encode_agent_kind("server"),
                )
            ).first()
            if conflict is not None:
                raise IntegrityError(
                    "Duplicate template agent name",
                    params={"name": name},
                    orig=Exception(f"UNIQUE constraint: name={name!r}"),
                )
            row = SqlAgent(
                id=agent_id,
                created_at=created_at,
                name=name,
                bundle_location=bundle_location,
                version=1,
                kind=encode_agent_kind("server"),
                description=description,
            )
            session.add(row)
            return sql_agent_to_entity(row)

        return run_write_transaction(self._session_immediate, "create_agent", write)

    def get(self, agent_id: str) -> Agent | None:
        """
        Fetch an agent by its unique ID.

        :param agent_id: Unique agent identifier,
            e.g. ``"agent_abc123"``.
        :returns: The :class:`Agent` if found, otherwise ``None``.
        """
        return self._get_agent(agent_id, include_project=False)

    def get_for_factory(self, agent_id: str) -> Agent | None:
        """Read the deferred project reference after the Factory gate."""
        return self._get_agent(agent_id, include_project=True)

    def _get_agent(self, agent_id: str, *, include_project: bool) -> Agent | None:
        from sqlalchemy.orm import undefer

        with self._session("select_agent_by_id") as session:
            row = session.get(
                SqlAgent,
                (current_workspace_id(), agent_id),
                options=[undefer(SqlAgent.project_id)] if include_project else [],
            )
            if row is None:
                return None
        # For session-scoped agents, derive the owning conversation id
        # from the forward pointer so callers can use agent.session_id.
        # Runs outside the Omnigent session: the lookup targets the AP DB.
        session_id: str | None = None
        if row.kind == encode_agent_kind("user"):
            session_id = self._session_id_for_agent(agent_id)
        return sql_agent_to_entity(row, session_id=session_id)

    def get_by_name(self, name: str) -> Agent | None:
        """
        Look up a registered template agent by its unique name.

        Only agents with ``kind = 'template'`` are returned; session-scoped
        copies bound to a specific conversation are excluded.

        :param name: The template agent's unique name,
            e.g. ``"code-assistant"``.
        :returns: The :class:`Agent` if found, otherwise ``None``.
        """
        with self._session("select_agent_by_name") as session:
            row = session.execute(
                select(SqlAgent).where(
                    SqlAgent.workspace_id == current_workspace_id(),
                    SqlAgent.name == name,
                    SqlAgent.kind == encode_agent_kind("server"),
                )
            ).scalar_one_or_none()
            return sql_agent_to_entity(row) if row else None

    def list(
        self,
        limit: int = 20,
        after: str | None = None,
        before: str | None = None,
        order: str = "desc",
    ) -> PagedList[Agent]:
        """
        List server agents with cursor-based pagination.

        Only server agents (``kind`` server, no owner) are returned, so the walk
        seeks ``ix_agents_kind_owner_created``; user agents are excluded.

        :param limit: Maximum number of agents to return.
        :param after: Cursor agent ID; return agents appearing
            after this agent in sort order,
            e.g. ``"agent_abc123"``.
        :param before: Cursor agent ID; return agents appearing
            before this agent in sort order.
        :param order: Sort direction, ``"desc"`` or ``"asc"``.
        :returns: A :class:`PagedList` of :class:`Agent` objects.
        """
        with self._session("list_agents") as session:
            is_desc = order == "desc"
            sort_fn = desc if is_desc else asc
            # Server agents never have an owner; fixing created_by lets the walk use
            # ix_agents_kind_owner_created in created_at order.
            is_template = and_(
                SqlAgent.kind == encode_agent_kind("server"), SqlAgent.created_by.is_(None)
            )
            in_workspace = SqlAgent.workspace_id == current_workspace_id()
            stmt = select(SqlAgent).where(in_workspace, is_template)
            # Seeking on the whole (created_at, id) key keeps a page's scan at
            # O(limit) even when many rows share the cursor's created_at.
            sort_key = (SqlAgent.created_at, SqlAgent.id)
            for cursor_id, newer in ((after, not is_desc), (before, is_desc)):
                if not cursor_id:
                    continue
                cursor_at = session.execute(
                    select(SqlAgent.created_at).where(
                        in_workspace, SqlAgent.id == cursor_id, is_template
                    )
                ).scalar_one_or_none()
                if cursor_at is None:
                    return PagedList(data=[], first_id=None, last_id=None, has_more=False)
                stmt = stmt.where(
                    keyset_after(
                        self._engine.dialect.name,
                        sort_key,
                        (cursor_at, cursor_id),
                        descending=not newer,
                    )
                )
            stmt = stmt.order_by(sort_fn(SqlAgent.created_at), sort_fn(SqlAgent.id)).limit(
                limit + 1
            )
            rows = list(session.execute(stmt).scalars().all())
            has_more = len(rows) > limit
            if has_more:
                rows = rows[:limit]
            entities = [sql_agent_to_entity(r) for r in rows]
            return PagedList(
                data=entities,
                first_id=entities[0].id if entities else None,
                last_id=entities[-1].id if entities else None,
                has_more=has_more,
            )

    def get_many(self, agent_ids: builtins.list[str]) -> dict[str, Agent]:
        """Batch-fetch agents in the current workspace, omitting missing ids."""
        if not agent_ids:
            return {}
        with self._session("load_agents") as session:
            rows = session.execute(
                select(SqlAgent).where(
                    SqlAgent.workspace_id == current_workspace_id(),
                    SqlAgent.id.in_(agent_ids),
                )
            ).scalars()
            return {row.id: sql_agent_to_entity(row) for row in rows}

    def get_names(self, agent_ids: builtins.list[str]) -> dict[str, str]:
        """
        Batch-fetch agent names for a list of IDs.

        Uses a single SQL ``IN`` query. IDs not found in the store
        are omitted from the result.

        :param agent_ids: List of agent identifiers to look up,
            e.g. ``["ag_abc123", "ag_def456"]``.
        :returns: Mapping of ``{agent_id: agent_name}`` for found
            agents.
        """
        if not agent_ids:
            return {}
        with self._session("select_agent_names") as session:
            rows = session.execute(
                select(SqlAgent.id, SqlAgent.name).where(
                    SqlAgent.workspace_id == current_workspace_id(),
                    SqlAgent.id.in_(agent_ids),
                )
            ).all()
            return {row.id: row.name for row in rows}

    def update(
        self,
        agent_id: str,
        bundle_location: str,
        created_by: str | None = None,
        *,
        description: str | None = _UNSET,
    ) -> Agent | None:
        """
        Update an agent's bundle location, bump version, and set
        ``updated_at``.

        :param agent_id: Unique agent identifier,
            e.g. ``"agent_abc123"``.
        :param bundle_location: New artifact store key for the
            bundle, e.g. ``"ag_abc123/a1b2c3d4e5f6..."``.
        :param created_by: When set, records the owner only if the row
            is a user agent without one (claim-on-write). Heals
            pre-migration session-scoped rows on their first authorized
            mutation; ``None`` leaves any existing owner untouched.
        :param description: Replacement description; omit to preserve, or pass
            ``None`` to clear it.
        :returns: The updated :class:`Agent`, or ``None`` if not
            found.
        """
        updated_at = now_epoch()

        def write(session: Session) -> SqlAgent | None:
            stmt = (
                update(SqlAgent)
                .where(
                    SqlAgent.workspace_id == current_workspace_id(),
                    SqlAgent.id == agent_id,
                )
                .values(
                    bundle_location=bundle_location,
                    version=SqlAgent.version + 1,
                    updated_at=updated_at,
                )
            )
            if description is not _UNSET:
                stmt = stmt.values(description=description)
            if created_by is not None:
                stmt = stmt.values(
                    created_by=case(
                        (
                            and_(
                                SqlAgent.kind == encode_agent_kind("user"),
                                SqlAgent.created_by.is_(None),
                            ),
                            created_by,
                        ),
                        else_=SqlAgent.created_by,
                    )
                )
            result = cast(CursorResult[tuple[object]], session.execute(stmt))
            if result.rowcount == 0:
                return None
            return session.get(SqlAgent, (current_workspace_id(), agent_id))

        row = run_write_transaction(self._session_immediate, "update_agent", write)
        if row is None:
            return None
        # Reverse lookup targets the AP DB — see _session_id_for_agent.
        session_id: str | None = None
        if row.kind == encode_agent_kind("user"):
            session_id = self._session_id_for_agent(agent_id)
        return sql_agent_to_entity(row, session_id=session_id)

    @property
    def supports_config_edit(self) -> bool:
        """Configuration edits compare and update the revision atomically."""
        return True

    def update_configuration(
        self,
        expected: Agent,
        bundle_location: str,
        *,
        description: str | None,
        created_by: str | None = None,
    ) -> Agent | None:
        """Atomically compare the observed revision and replace its configuration.

        Identical delete/recreate within one second can match the old revision;
        creation timestamps have second precision and versions restart at one.
        """
        matches = (
            SqlAgent.workspace_id == current_workspace_id(),
            SqlAgent.id == expected.id,
            SqlAgent.created_at == expected.created_at,
            SqlAgent.kind == encode_agent_kind(expected.kind),
            SqlAgent.created_by == expected.created_by,
            SqlAgent.version == expected.version,
            SqlAgent.bundle_location == expected.bundle_location,
        )
        claim_owner = (
            created_by is not None and expected.created_by is None and expected.kind == "user"
        )
        unchanged = (
            bundle_location == expected.bundle_location
            and description == expected.description
            and not claim_owner
        )
        updated_at = now_epoch()

        def write(session: Session) -> SqlAgent | None:
            if unchanged:
                return session.execute(
                    select(SqlAgent).where(*matches).with_for_update()
                ).scalar_one_or_none()
            result = cast(
                CursorResult[tuple[object]],
                session.execute(
                    update(SqlAgent)
                    .where(*matches)
                    .values(
                        bundle_location=bundle_location,
                        description=description,
                        created_by=created_by if claim_owner else expected.created_by,
                        version=SqlAgent.version + 1,
                        updated_at=updated_at,
                    )
                ),
            )
            if result.rowcount == 0:
                return None
            return session.get(SqlAgent, (current_workspace_id(), expected.id))

        row = run_write_transaction(self._session_immediate, "edit_agent_configuration", write)
        if row is None:
            return None
        session_id = (
            self._session_id_for_agent(row.id) if row.kind == encode_agent_kind("user") else None
        )
        return sql_agent_to_entity(row, session_id=session_id)

    def delete(self, agent_id: str) -> bool:
        """
        Delete an agent by ID.

        :param agent_id: Unique agent identifier,
            e.g. ``"agent_abc123"``.
        :returns: ``True`` if the agent was deleted, ``False`` if
            it did not exist.
        """

        def write(session: Session) -> bool:
            row = session.get(SqlAgent, (current_workspace_id(), agent_id))
            if not row:
                return False
            session.delete(row)
            return True

        return run_write_transaction(self._session_immediate, "delete_agent", write)

    @property
    def supports_user_agents(self) -> bool:
        """User agents are stored as ``kind = user`` rows owned via ``created_by``."""
        return True

    def create_user_agent(
        self,
        agent_id: str,
        name: str,
        bundle_location: str,
        owner: str | None,
        description: str | None = None,
        *,
        project_id: str | None = None,
    ) -> Agent:
        """
        Insert a user agent owned by *owner*.

        :param agent_id: Id for the new row, e.g. ``"0f1a2b3c..."``.
        :param name: Agent name, e.g. ``"orion"``.
        :param bundle_location: Artifact key, ``"<agent_id>/<sha256>"``.
        :param owner: Owning user id, or ``None`` on an auth-less server.
        :param description: Optional description.
        :param project_id: The project it belongs to, or ``None`` for a personal agent.
        :returns: The created :class:`Agent`.
        :raises IntegrityError: When a row with *agent_id* already exists.
        """
        created_at = now_epoch()

        def write(session: Session) -> Agent:
            row = SqlAgent(
                id=agent_id,
                created_at=created_at,
                name=name,
                bundle_location=bundle_location,
                version=1,
                kind=encode_agent_kind("user"),
                description=description,
                created_by=owner,
            )
            if project_id is not None:
                row.project_id = project_id
            session.add(row)
            return sql_agent_to_entity(row)

        return run_write_transaction(self._session_immediate, "create_user_agent", write)

    def create_project_agent(
        self,
        agent_id: str,
        name: str,
        bundle_location: str,
        *,
        owner: str | None,
        project_id: str,
        description: str | None = None,
    ) -> Agent:
        """Insert *owner*'s agent in *project_id* (see :meth:`AgentStore.create_project_agent`)."""
        return self.create_user_agent(
            agent_id, name, bundle_location, owner, description, project_id=project_id
        )

    def list_project_agents(
        self,
        owner: str | None,
        project_id: str,
        limit: int = 50,
        after: str | None = None,
    ) -> PagedList[Agent]:
        """*owner*'s agents in *project_id*, newest first, paged like personal ones."""
        return self._list_owned(owner, project_id, limit, after)

    def promote_project_agent(
        self, agent_id: str, *, owner: str | None, project_id: str
    ) -> Agent | None:
        """Clear the agent's project (see :meth:`AgentStore.promote_project_agent`)."""

        from sqlalchemy.orm import undefer

        def write(session: Session) -> Agent | None:
            row = session.get(
                SqlAgent,
                (current_workspace_id(), agent_id),
                with_for_update=True,
                options=[undefer(SqlAgent.project_id)],
            )
            if (
                row is None
                or row.kind != encode_agent_kind("user")
                or row.created_by != owner
                or row.project_id != project_id
            ):
                return None
            row.project_id = None
            row.updated_at = now_epoch()
            return sql_agent_to_entity(row)

        return run_write_transaction(self._session_immediate, "promote_project_agent", write)

    def list_user_agents(
        self,
        owner: str | None,
        limit: int = 50,
        after: str | None = None,
    ) -> PagedList[Agent]:
        """
        List *owner*'s own agents, newest first (see :meth:`AgentStore.list_user_agents`).

        One keyset seek on ``ix_agents_kind_owner_created`` reading at most
        ``_USER_AGENT_READ_CAP`` rows.

        :param owner: Owning user id, or ``None`` on an auth-less server.
        :param limit: Maximum agents to return, e.g. ``50``.
        :param after: ``last_id`` of the previous page.
        :returns: The page; ``last_id`` is the last row read.
        :raises StaleCursorError: When the *after* row no longer exists.
        """
        return self._list_owned(owner, None, limit, after)

    def _list_owned(
        self,
        owner: str | None,
        project_id: str | None,
        limit: int,
        after: str | None,
    ) -> PagedList[Agent]:
        """List owned originals; only a gated project listing reads the project column."""
        mine = (
            SqlAgent.workspace_id == current_workspace_id(),
            SqlAgent.kind == encode_agent_kind("user"),
            SqlAgent.created_by == owner,
        )
        from sqlalchemy.orm import undefer

        if project_id is not None:
            mine = (*mine, SqlAgent.project_id == project_id)
        session_context = (
            self._session("list_user_agents")
            if project_id is None
            else self._session("list_project_agents")
        )
        with session_context as session:
            stmt = select(SqlAgent).where(*mine)
            if project_id is not None:
                stmt = stmt.options(undefer(SqlAgent.project_id))
            if after:
                cursor_at = session.execute(
                    select(SqlAgent.created_at).where(*mine, SqlAgent.id == after)
                ).scalar_one_or_none()
                if cursor_at is None:
                    raise StaleCursorError(after)
                stmt = stmt.where(
                    keyset_after(
                        self._engine.dialect.name,
                        (SqlAgent.created_at, SqlAgent.id),
                        (cursor_at, after),
                        descending=True,
                    )
                )
            stmt = stmt.order_by(desc(SqlAgent.created_at), desc(SqlAgent.id))
            rows = list(session.execute(stmt.limit(_USER_AGENT_READ_CAP + 1)).scalars())
            read = rows[:_USER_AGENT_READ_CAP]
            kept: builtins.list[Agent] = []
            consumed = 0
            for row in read:
                if len(kept) >= limit:
                    break
                consumed += 1
                if _is_original(row):
                    kept.append(sql_agent_to_entity(row))
            last_read = read[consumed - 1].id if consumed else None
        return PagedList(
            data=kept,
            first_id=kept[0].id if kept else None,
            last_id=last_read,
            has_more=len(rows) > consumed,
        )

    def list_personal_agents(
        self,
        owner: str | None,
        limit: int = 50,
        after: str | None = None,
    ) -> PagedList[Agent]:
        """
        List *owner*'s own agents outside any project, newest first.

        Unlike :meth:`list_user_agents`, this leaves out project role agents. One keyset
        seek on ``ix_agents_owner_project_created`` reading at most ``_USER_AGENT_READ_CAP``
        rows.

        :param owner: Owning user id, or ``None`` on an auth-less server.
        :param limit: Maximum agents to return, e.g. ``50``.
        :param after: ``last_id`` of the previous page.
        :returns: The page; ``last_id`` is the last row read.
        :raises StaleCursorError: When the *after* row no longer exists.
        """
        return self._owned_agent_page(owner, None, limit, after, originals_only=True)

    def _owned_agent_page(
        self,
        owner: str | None,
        project_id: str | None,
        limit: int,
        after: str | None,
        *,
        originals_only: bool,
    ) -> PagedList[Agent]:
        """One owner's user agents in one scope (personal when *project_id* is ``None``)."""
        owned = (
            SqlAgent.workspace_id == current_workspace_id(),
            SqlAgent.kind == encode_agent_kind("user"),
            SqlAgent.created_by == owner,
            SqlAgent.project_id.is_(None)
            if project_id is None
            else SqlAgent.project_id == project_id,
        )
        with self._session("list_personal_agents") as session:
            stmt = select(SqlAgent).where(*owned)
            if after:
                cursor_at = session.execute(
                    select(SqlAgent.created_at).where(*owned, SqlAgent.id == after)
                ).scalar_one_or_none()
                if cursor_at is None:
                    raise StaleCursorError(after)
                # The non-strict bound makes the index seek start at the cursor.
                stmt = stmt.where(
                    SqlAgent.created_at <= cursor_at,
                    or_(
                        SqlAgent.created_at < cursor_at,
                        and_(SqlAgent.created_at == cursor_at, SqlAgent.id < after),
                    ),
                )
            stmt = stmt.order_by(desc(SqlAgent.created_at), desc(SqlAgent.id))
            read_cap = _USER_AGENT_READ_CAP if originals_only else limit
            rows = list(session.execute(stmt.limit(read_cap + 1)).scalars())
            read = rows[:read_cap]
            kept: builtins.list[Agent] = []
            consumed = 0
            for row in read:
                if len(kept) >= limit:
                    break
                consumed += 1
                if not originals_only or _is_original(row):
                    kept.append(sql_agent_to_entity(row))
            last_read = read[consumed - 1].id if consumed else None
        return PagedList(
            data=kept,
            first_id=kept[0].id if kept else None,
            last_id=last_read,
            has_more=len(rows) > consumed,
        )

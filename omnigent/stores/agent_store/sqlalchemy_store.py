"""SQLAlchemy-backed agent store."""

from __future__ import annotations

import builtins
import logging
import threading
import weakref
from collections import OrderedDict
from collections.abc import Callable
from typing import cast

import sqlalchemy as sa
from sqlalchemy import CursorResult, and_, asc, case, desc, select, update
from sqlalchemy import inspect as sa_inspect
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.orm import Session

from omnigent.db.converters import sql_agent_to_entity
from omnigent.db.db_models import (
    SqlAgent,
    SqlConversation,
    SqlProject,
    current_workspace_id,
)
from omnigent.db.enum_codecs import encode_agent_kind
from omnigent.db.keyset import keyset_after
from omnigent.db.query_context import query_name_scope
from omnigent.db.utils import (
    SchemaPolicy,
    get_or_create_conversation_engine,
    get_or_create_engine,
    make_named_managed_session_maker,
    now_epoch,
    release_shared_read_session,
    run_write_transaction,
    schema_options,
)
from omnigent.entities import Agent, PagedList
from omnigent.errors import ErrorCode, OmnigentError, StaleCursorError
from omnigent.server.feature_flags import bounded_store_reads_p1_enabled
from omnigent.stores.agent_store import _UNSET, AgentStore, is_original_agent
from omnigent.util.uuid import parse_uuid

# ponytail: fixed read cap per "my agents" call. A user with more fork/switch
# copies than this newer than an original sees that original only on a later
# page; upgrade path is a column marking copies.
_logger = logging.getLogger(__name__)

_USER_AGENT_READ_CAP = 50
#: The orphan-recovery walk reads this many index entries per personal
#: listing — project ids in index order, duplicates and all, so it makes
#: resumable progress even through a project with more agents than this.
_RECOVERY_WINDOW = 50
#: Where each process's orphan walk has reached, per workspace and owner:
#: the last project id that window read, or ``None`` to start over. Bounded,
#: so a process serving many owners cannot grow it without end; an eviction or
#: a restart only rewinds that owner's walk, which the next listings redo.
_RECOVERY_CURSORS: OrderedDict[tuple[int, str | None], str | None] = OrderedDict()
_RECOVERY_CURSOR_CAP = 1024
#: Guards the cursor table's compound steps — a read with its touch, a write
#: with its touch and its evictions — never any database work, so worker
#: threads take turns over the table and an eviction cannot strike between
#: one thread's steps and fail its listing.
_RECOVERY_CURSOR_LOCK = threading.Lock()


def _recovery_cursor(workspace_id: int, owner: str | None) -> str | None:
    """The orphan walk's current position for this workspace and owner, as a
    project id in the column's hex spelling."""
    key = (workspace_id, owner)
    with _RECOVERY_CURSOR_LOCK:
        cursor = _RECOVERY_CURSORS.get(key)
        if key in _RECOVERY_CURSORS:
            # Tolerant of a touch on an absent key, though the lock already
            # keeps an eviction from striking between the two steps.
            _RECOVERY_CURSORS.move_to_end(key)
    return cursor


def _remember_recovery_cursor(workspace_id: int, owner: str | None, cursor: str | None) -> None:
    """Advance (or rewind, for ``None``) the orphan walk for one owner."""
    key = (workspace_id, owner)
    with _RECOVERY_CURSOR_LOCK:
        _RECOVERY_CURSORS[key] = cursor
        _RECOVERY_CURSORS.move_to_end(key)
        while len(_RECOVERY_CURSORS) > _RECOVERY_CURSOR_CAP:
            _RECOVERY_CURSORS.popitem(last=False)


# One detachment batch per statement, bounded like the identity cleanup a
# project deletion runs beside it.
_DETACH_BATCH = 200

# Largest primary-key IN list one bounded ``get_many`` statement may carry.
# Cloudflare D1 caps a single statement at 100 binds (workspace_id + <=99 agent ids).
_LOAD_AGENTS_CHUNK_SIZE = 200
_LOAD_AGENTS_D1_CHUNK_SIZE = 99


def _load_agents_chunk_size(dialect_name: str) -> int:
    """Return the primary-key IN-list cap for *dialect_name*."""
    if dialect_name == "cloudflare_d1":
        return min(_LOAD_AGENTS_CHUNK_SIZE, _LOAD_AGENTS_D1_CHUNK_SIZE)
    return _LOAD_AGENTS_CHUNK_SIZE


#: Whether ``agents.project_id`` exists, asked once per engine: the schema is
#: at head wherever :func:`get_or_create_engine` upgrades it, so a store built
#: on an engine knows its columns for the process's life. Keyed by engine, and
#: engines are keyed by URI, so a database upgraded between stores is only ever
#: seen through the engine that upgraded it.
_PROJECT_COLUMN_READY: weakref.WeakKeyDictionary[sa.Engine, bool] = weakref.WeakKeyDictionary()


def _project_column_ready(engine: sa.Engine) -> bool:
    """Whether this database already has Factory's additive ``agents.project_id``.

    Detachment must run whenever the column exists — a project deleted while
    Factory is off must not leave its agents pointing at it — and must never
    name the column on a database that hasn't applied the revision. A failed
    look is not cached: it reads as "not ready", the safe side, and the next
    store on the engine asks again.
    """
    ready = _PROJECT_COLUMN_READY.get(engine)
    if ready is not None:
        return ready
    try:
        with query_name_scope("omnigent.agent_store.inspect_project_column"):
            columns = sa_inspect(engine).get_columns("agents")
    except SQLAlchemyError:
        return False
    ready = any(column["name"] == "project_id" for column in columns)
    _PROJECT_COLUMN_READY[engine] = ready
    return ready


#: Bounded detachment attempts per delete, like project deletion's other drains.
_DETACH_MAX_BATCHES = 50


def _is_original(row: SqlAgent) -> bool:
    """Whether the row's bundle is stored under its own id (not a fork/switch copy)."""
    return is_original_agent(row.id, row.bundle_location)


class SqlAlchemyAgentStore(AgentStore):
    """
    SQLAlchemy-backed implementation of :class:`AgentStore`.

    Persists agents in a relational database via SQLAlchemy ORM.
    """

    def __init__(
        self,
        storage_location: str,
        conversation_storage_location: str | None = None,
        *,
        schema_policy: SchemaPolicy = "create",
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
        self._engine = get_or_create_engine(storage_location, **schema_options(schema_policy))
        self._session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.agent_store",
        )
        self._unshared_session = make_named_managed_session_maker(
            self._engine,
            query_name_prefix="omnigent.agent_store",
            reuse_shared_reads=False,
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
            else get_or_create_conversation_engine(conv_uri, **schema_options(schema_policy))
        )
        self._conv_session = make_named_managed_session_maker(
            self._conv_engine,
            query_name_prefix="omnigent.agent_store",
        )
        # The Factory gate, unset until the server registers it: resolved for
        # the owner whose agents a listing reads, never a "might be enabled"
        # answer, so a personal listing filters project agents out in SQL only
        # while Factory is on for that owner.
        self._factory_available: Callable[[str | None], bool] | None = None
        # Schema readiness, asked once above: what detachment may touch, where
        # the Factory gate above is what a listing may show.
        self._project_column_ready = _project_column_ready(self._engine)

    def set_factory_available(self, available: Callable[[str | None], bool]) -> None:
        """Note when Factory can run for an owner — the gate its runtime uses.

        A project agent exists for its project's roles and forks, not for the
        owner's own chats, so while Factory is on for *owner* the personal
        listing filters them out in SQL, where ``ix_agents_owner_project_created``
        leads with the owner's own agents (``project_id IS NULL``). With
        Factory off for the owner the listing stays as it was, naming no
        column a database that hasn't applied Factory's revision may not have.
        """
        self._factory_available = available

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
                select(SqlAgent.id)
                .with_hint(SqlAgent, "FORCE INDEX (ix_agents_name)", dialect_name="mysql")
                .where(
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
            # Bounded to two rows: a second match is refused, as it always was, not picked.
            row = session.execute(
                select(SqlAgent)
                .with_hint(SqlAgent, "FORCE INDEX (ix_agents_name)", dialect_name="mysql")
                .where(
                    SqlAgent.workspace_id == current_workspace_id(),
                    SqlAgent.name == name,
                    SqlAgent.kind == encode_agent_kind("server"),
                )
                .limit(2)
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
            stmt = (
                select(SqlAgent)
                .with_hint(
                    SqlAgent, "FORCE INDEX (ix_agents_kind_owner_created)", dialect_name="mysql"
                )
                .where(in_workspace, is_template)
            )
            # Seeking on the whole (created_at, id) key keeps a page's scan at
            # O(limit) even when many rows share the cursor's created_at.
            sort_key = (SqlAgent.created_at, SqlAgent.id)
            for cursor_id, newer in ((after, not is_desc), (before, is_desc)):
                if not cursor_id:
                    continue
                cursor_at = session.execute(
                    select(SqlAgent.created_at)
                    .with_hint(SqlAgent, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                    .where(in_workspace, SqlAgent.id == cursor_id, is_template)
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

    def get_many(
        self, agent_ids: builtins.list[str], *, include_project: bool = False
    ) -> dict[str, Agent]:
        """Batch-fetch agents in the current workspace, omitting missing ids."""
        if not agent_ids:
            return {}
        if bounded_store_reads_p1_enabled():
            # Deduplicate DB-equivalent 16-byte UUID spellings (bare hex, dashed, ag_-prefixed)
            # while passing non-UUID and short-decoded strings through verbatim for legacy parity.
            canonical_ids: set[str] = set()
            passthrough_ids: builtins.list[str] = []
            for aid in dict.fromkeys(agent_ids):
                parsed = parse_uuid(aid)
                if parsed is not None:
                    canonical_ids.add(parsed)
                else:
                    passthrough_ids.append(aid)
            query_ids = sorted(canonical_ids) + passthrough_ids
            chunk_size = _load_agents_chunk_size(self._engine.dialect.name)
            multi_chunk = len(query_ids) > chunk_size
            if multi_chunk:
                # Release any ambient shared_read_scope() checkout before opening sequential
                # per-chunk transactions so pool_size=1, max_overflow=0 never deadlocks.
                release_shared_read_session(self._engine)
            session_maker = self._unshared_session if multi_chunk else self._session
            workspace_id = current_workspace_id()
            result: dict[str, Agent] = {}
            for start in range(0, len(query_ids), chunk_size):
                chunk = query_ids[start : start + chunk_size]
                stmt = (
                    select(SqlAgent)
                    .with_hint(SqlAgent, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                    .where(
                        SqlAgent.workspace_id == workspace_id,
                        SqlAgent.id.in_(chunk),
                    )
                )
                if include_project:
                    from sqlalchemy.orm import undefer

                    stmt = stmt.options(undefer(SqlAgent.project_id))
                with session_maker("load_agents") as session:
                    for row in session.scalars(stmt):
                        result[row.id] = sql_agent_to_entity(row)
            return result

        statement = select(SqlAgent).where(
            SqlAgent.workspace_id == current_workspace_id(),
            SqlAgent.id.in_(agent_ids),
        )
        if include_project:
            from sqlalchemy.orm import undefer

            statement = statement.options(undefer(SqlAgent.project_id))
        with self._session("load_agents") as session:
            return {row.id: sql_agent_to_entity(row) for row in session.scalars(statement)}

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
        :param project_id: The project it belongs to, or ``None`` for a personal
            agent. The insert locks that project's row and shares the lock with
            project deletion, so an agent never lands in a project whose
            deletion has committed.
        :returns: The created :class:`Agent`.
        :raises IntegrityError: When a row with *agent_id* already exists.
        :raises OmnigentError: ``NOT_FOUND`` when *project_id* names no project.
        """
        created_at = now_epoch()

        def write(session: Session) -> Agent:
            if project_id is not None:
                locked = session.get(
                    SqlProject, (current_workspace_id(), project_id), with_for_update=True
                )
                if locked is None:
                    raise OmnigentError("Project not found", code=ErrorCode.NOT_FOUND)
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

    def detach_project_agents(
        self, project_id: str, *, owner: str | None, max_batches: int = _DETACH_MAX_BATCHES
    ) -> bool:
        """Detach the project's agents, one bounded batch per transaction
        (see :meth:`AgentStore.detach_project_agents`).

        Each batch commits on its own, so a caller asked to retry continues
        where the last one stopped instead of replaying every row. This is
        the one gate for detachment's agent work: the schema must have the
        project column, and Factory must be live for *owner* — the same
        owner-resolved flag the personal listing filters by — so a server
        with Factory off runs no detachment statement at all; whatever it
        leaves, the listing's recovery returns once Factory is on again.
        """
        if (
            not self._project_column_ready
            or self._factory_available is None
            or not self._factory_available(owner)
        ):
            return True

        def write(session: Session) -> int:
            return self._detach_project_agents_batch(session, owner, project_id)

        for _ in range(max_batches):
            if run_write_transaction(self._session_immediate, "detach_project_agents", write) < (
                _DETACH_BATCH
            ):
                return True
        return False

    def _detach_project_agents_batch(
        self, session: Session, owner: str | None, project_id: str
    ) -> int:
        """Make one bounded batch of *owner*'s agents in *project_id* personal,
        in the caller's transaction, and return how many it detached.

        A project's lists and promotion die with the project, and its agents
        stay owned by the same person, so project deletion detaches them —
        exactly what promotion does, touching no other column and deleting
        no row: sessions and ids keep working. Each read takes the oldest
        rows still scoped to the project, ordered the way the owner-project
        index reads them, so a batch never scans past its own limit. The
        caller holds the project row's lock, and every insert of a project
        agent takes the same lock, so an agent racing the deletion is either
        detached here or its insert finds the project gone. Names the
        additive project column, so it runs only where the database has it:
        a project deleted while Factory is off must not leave its agents
        pointing at it, and a database that hasn't applied the revision must
        never hear the column's name.
        """
        if not self._project_column_ready:
            return 0
        owned = (
            SqlAgent.created_by == owner if owner is not None else SqlAgent.created_by.is_(None)
        )
        ids = builtins.list(
            session.scalars(
                select(SqlAgent.id)
                .with_hint(
                    SqlAgent,
                    "FORCE INDEX (ix_agents_owner_project_created)",
                    dialect_name="mysql",
                )
                .where(
                    SqlAgent.workspace_id == current_workspace_id(),
                    SqlAgent.kind == encode_agent_kind("user"),
                    owned,
                    SqlAgent.project_id == project_id,
                )
                # The index reads (created_at, id) after the fixed owner and
                # project columns, so it serves the filter, the order and the
                # limit without sorting the range it scans.
                .order_by(SqlAgent.created_at, SqlAgent.id)
                .limit(_DETACH_BATCH)
            )
        )
        if not ids:
            return 0
        session.execute(
            update(SqlAgent)
            .prefix_with(
                "/* queryName=omnigent.agent_store.detach_project_agents */",
                dialect="mysql",
            )
            .where(
                SqlAgent.workspace_id == current_workspace_id(),
                SqlAgent.id.in_(ids),
            )
            .values(project_id=None, updated_at=now_epoch())
        )
        return len(ids)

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
            # A personal agent shows in the owner's own lists again.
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

        Project agents the owner added appear; the ones Factory minted for project
        roles don't, since each exists for one role, not for the owner's chats.

        One keyset seek on ``ix_agents_kind_owner_created``, or on
        ``ix_agents_owner_project_created`` while Factory filters project agents
        out, reading at most ``_USER_AGENT_READ_CAP`` rows.

        :param owner: Owning user id, or ``None`` on an auth-less server.
        :param limit: Maximum agents to return, e.g. ``50``.
        :param after: ``last_id`` of the previous page.
        :returns: The page; ``last_id`` is the last row read.
        :raises StaleCursorError: When the *after* row no longer exists.
        """
        # While the filter is active, an agent scoped to a project that is
        # already gone would be hidden with nothing left to recover it
        # through, so the listing first returns such orphans to the owner —
        # this page then finds them where the filter reads. The flag is the
        # owner's own, resolved live: a "might be enabled" answer would run
        # recovery for owners Factory is off for.
        if self._factory_available is not None and self._factory_available(owner):
            self._recover_orphaned_project_agents(owner)
        return self._list_owned(owner, None, limit, after)

    def _recover_orphaned_project_agents(self, owner: str | None) -> None:
        """Return agents whose project is gone to their owner, one bounded walk
        per personal listing.

        An older replica, or a deletion this store's detachment never reached,
        can leave an agent scoped to a project that no longer exists; once
        Factory is on for the owner, the personal listing's filter would hide
        it with nothing left to recover it through — its project's listing and
        promotion die with the project. Each listing walks the owner's
        project-scoped rows in index order: one window of index entries,
        ordered by ``project_id`` behind the equality prefix, so the index
        serves the filter, the order and the limit and a window never scans
        past its own length. The projects the window names are checked by
        their key, and the ones that are gone have their agents detached by
        the bounded batch the deletion itself uses. The walk remembers where
        it stopped — in this process, per workspace and owner, in a bounded
        table that rewinds an owner when it is evicted or the process
        restarts — and wraps to the start once it runs off the end, so every
        listing makes progress and no orphan hides behind a full window of
        newer live-project agents forever. Best-effort: a failure never fails
        the listing, and the walk resumes where it stopped. Names the project
        column, so it runs only where the database has it, under the owner's
        own resolved flag — the same gate as the filter, since only a filtered
        listing can hide an orphan.
        """
        if not self._project_column_ready:
            return
        workspace_id = current_workspace_id()
        owned = (
            SqlAgent.created_by == owner if owner is not None else SqlAgent.created_by.is_(None)
        )
        try:
            with self._session("recover_orphaned_project_agents") as session:
                predicates = [
                    SqlAgent.workspace_id == workspace_id,
                    SqlAgent.kind == encode_agent_kind("user"),
                    owned,
                    SqlAgent.project_id.isnot(None),
                ]
                cursor = _recovery_cursor(workspace_id, owner)
                if cursor is not None:
                    predicates.append(SqlAgent.project_id > cursor)
                # The column's codec hands back project ids in their hex
                # spelling; the cursor, the comparisons and the detach below
                # all use the same one.
                window = [
                    project_id
                    for project_id in session.scalars(
                        select(SqlAgent.project_id)
                        .with_hint(
                            SqlAgent,
                            "FORCE INDEX (ix_agents_owner_project_created)",
                            dialect_name="mysql",
                        )
                        .where(*predicates)
                        .order_by(SqlAgent.project_id)
                        .limit(_RECOVERY_WINDOW)
                    )
                    if project_id is not None
                ]
                if not window:
                    # The walk ran off the end: the next listing starts over.
                    _remember_recovery_cursor(workspace_id, owner, None)
                    return
                distinct = sorted(set(window))
                live = {
                    project_id
                    for project_id in session.scalars(
                        select(SqlProject.id).where(
                            SqlProject.workspace_id == workspace_id,
                            SqlProject.id.in_(distinct),
                        )
                    )
                    if project_id is not None
                }
            # Where this listing's walk stopped, dupes and all — or the start,
            # when a short window says it ran off the end. The projects it
            # found gone are detached one bounded batch at a time, so a
            # project with more agents than a batch continues on a later walk.
            _remember_recovery_cursor(
                workspace_id, owner, window[-1] if len(window) >= _RECOVERY_WINDOW else None
            )
            for project_id in sorted(set(window) - live):
                self.detach_project_agents(project_id, owner=owner, max_batches=1)
        except SQLAlchemyError:
            # Recovery rides on a listing; it must never fail the ride.
            _logger.debug(
                "Could not return an orphaned project agent to its owner",
                exc_info=True,
            )

    def _list_owned(
        self,
        owner: str | None,
        project_id: str | None,
        limit: int,
        after: str | None,
    ) -> PagedList[Agent]:
        """List owned originals; only a gated listing names the project column.

        A personal listing filters project agents out in SQL — they exist for
        their project, not for the owner's own chats, and filtering after the
        page would let enough of them spend the listing's pages — but only
        while Factory is available, since its additive ``project_id`` column
        exists only where Factory is. Without Factory no project agent can
        exist, and the listing stays as it was.
        """
        mine = (
            SqlAgent.workspace_id == current_workspace_id(),
            SqlAgent.kind == encode_agent_kind("user"),
            SqlAgent.created_by == owner,
        )
        from sqlalchemy.orm import undefer

        # A project filter seeks the owner-project index; without one the owner
        # index serves the filter and the created_at order.
        index = "ix_agents_kind_owner_created"
        if project_id is not None:
            mine = (*mine, SqlAgent.project_id == project_id)
            index = "ix_agents_owner_project_created"
        elif (
            self._factory_available is not None
            and self._factory_available(owner)
            # The filter names the additive column, so it also waits for the
            # schema to have it: a dynamic provider can resolve Factory on
            # for an owner whose database has not applied the revision.
            and self._project_column_ready
        ):
            mine = (*mine, SqlAgent.project_id.is_(None))
            index = "ix_agents_owner_project_created"
        session_context = (
            self._session("list_user_agents")
            if project_id is None
            else self._session("list_project_agents")
        )
        with session_context as session:
            stmt = (
                select(SqlAgent)
                .with_hint(SqlAgent, f"FORCE INDEX ({index})", dialect_name="mysql")
                .where(*mine)
            )
            if project_id is not None:
                stmt = stmt.options(undefer(SqlAgent.project_id))
            if after:
                cursor_at = session.execute(
                    select(SqlAgent.created_at)
                    .with_hint(SqlAgent, "FORCE INDEX (PRIMARY)", dialect_name="mysql")
                    .where(*mine, SqlAgent.id == after)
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

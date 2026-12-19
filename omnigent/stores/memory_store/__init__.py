"""Long-term memory persistence contract.

One interface sits behind the ``memory_*`` tools and the ``/v1/memory`` routes.
Backends (SQLAlchemy by default, Hindsight on request, and deployment-specific
stores) implement it, so a tool behaves the same on every backend.

The contract is deliberately the common subset of what backends can do:

* entries are keyed by ``(workspace, actor, path)``; the workspace comes from
  the ambient :func:`omnigent.db.db_models.current_workspace_id` scope;
* a path cannot be renamed;
* listing is paginated, in an order the backend chooses;
* search is optional (:attr:`MemoryStore.supports_search`); where offered it
  covers a single actor and returns at most :data:`MAX_SEARCH_LIMIT` hits,
  ranked, without pagination;
* there are no versions or etags; a write replaces the entry at its path.

The :class:`MemoryActor` is whose memory it is. Callers derive it from the
authenticated user, or from a Factory session the server has verified. It is
never accepted from an agent or a request body.
"""

from __future__ import annotations

import builtins
from abc import ABC, abstractmethod
from collections.abc import Mapping
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from omnigent.errors import ErrorCode, OmnigentError

if TYPE_CHECKING:
    from omnigent.db.utils import SchemaPolicy

# An owner's id within its type: for a user, up to the 128 characters other
# tables store for a user id.
MAX_ACTOR_ID_LENGTH = 128
ACTOR_TYPE_USER = "user"
# A Factory role's agent, shared by every project and role that runs it.
ACTOR_TYPE_AGENT = "agent"
# A Factory project, read by its roles and written by its Lead.
ACTOR_TYPE_PROJECT = "project"
# Kinds of memory owner. A backend must keep owners of different types apart.
ACTOR_TYPES: frozenset[str] = frozenset({ACTOR_TYPE_USER, ACTOR_TYPE_AGENT, ACTOR_TYPE_PROJECT})
MAX_PATH_LENGTH = 512
MAX_DESCRIPTION_LENGTH = 512
# UTF-8 bytes before compression. Leaves headroom for zstd framing under the
# SQLAlchemy backend's 16,383-byte stored column (``MEMORY_CONTENT_MAX_STORED_BYTES``).
MAX_CONTENT_BYTES = 16_000
MAX_SEARCH_LIMIT = 100
DEFAULT_SEARCH_LIMIT = 10
MAX_PAGE_SIZE = 100
DEFAULT_PAGE_SIZE = 100
_PATH_PUNCTUATION = frozenset("/-_. ")
MEMORY_SEARCH_UNSUPPORTED = "Memory search is not available on this memory backend"


@dataclass(frozen=True)
class MemoryActor:
    """
    Whose memory it is.

    :param type: Kind of owner, one of :data:`ACTOR_TYPES`, e.g. ``"user"``.
    :param id: The owner's id within its type, e.g. ``"alice"``.
    """

    type: str
    id: str


@dataclass(frozen=True)
class MemoryEntry:
    """
    One stored memory.

    :param actor: Owner of the memory, e.g. ``MemoryActor("user", "alice")``.
    :param path: Absolute, case-sensitive path, e.g. ``"/projects/api/gotchas"``.
    :param content: Markdown or plain text body.
    :param description: One-line summary returned with listings and search hits, or
        ``None``.
    :param created_at: Unix epoch seconds when the entry was first written.
    :param updated_at: Unix epoch seconds of the last write.
    :param entry_id: Stable opaque ID for stores supporting actor-scoped deletion by ID.
    """

    actor: MemoryActor
    path: str
    content: str
    description: str | None
    created_at: int
    updated_at: int
    entry_id: str | None = None


@dataclass(frozen=True)
class MemoryHit:
    """
    One ranked search result.

    :param entry: The matching entry.
    :param score: Backend-specific relevance; higher is better.
    """

    entry: MemoryEntry
    score: float


@dataclass(frozen=True)
class MemoryPage:
    """
    One page of :meth:`MemoryStore.list`.

    :param entries: Entries in the backend's listing order. ``content`` is empty:
        listing returns paths and descriptions only.
    :param next_page_token: Opaque token for the next page, or ``None``.
    """

    entries: list[MemoryEntry]
    next_page_token: str | None = None


def validate_actor(actor: MemoryActor) -> MemoryActor:
    """
    Reject a missing, unknown-type, empty or oversized actor.

    :param actor: Candidate owner.
    :returns: *actor* unchanged.
    :raises OmnigentError: ``INVALID_INPUT`` when unusable. Backends call this
        on every operation so a missing actor fails closed instead of falling
        back to a shared default.
    """
    if not isinstance(actor, MemoryActor):
        raise OmnigentError("actor is required", code=ErrorCode.INVALID_INPUT)
    if actor.type not in ACTOR_TYPES:
        raise OmnigentError(f"Unknown actor type {actor.type!r}", code=ErrorCode.INVALID_INPUT)
    if not isinstance(actor.id, str) or not actor.id.strip():
        raise OmnigentError("actor id is required", code=ErrorCode.INVALID_INPUT)
    if len(actor.id) > MAX_ACTOR_ID_LENGTH:
        raise OmnigentError(
            f"actor id exceeds {MAX_ACTOR_ID_LENGTH} characters", code=ErrorCode.INVALID_INPUT
        )
    return actor


def validate_path(path: str) -> str:
    """
    Require an absolute path of plain names.

    Each segment is letters, digits, spaces, ``-``, ``_`` and ``.``, does not start
    or end with a space, and is not ``.`` or ``..``. Paths are listed in later
    sessions' startup instructions, so they may not carry markup, quotes or line
    breaks.

    :param path: Candidate path, e.g. ``"/user/preferences/style"``.
    :returns: *path* unchanged.
    :raises OmnigentError: ``INVALID_INPUT`` when the path is malformed.
    """
    if not isinstance(path, str) or not path.startswith("/") or path == "/":
        raise OmnigentError(
            "path must be absolute, e.g. '/user/preferences'", code=ErrorCode.INVALID_INPUT
        )
    if len(path) > MAX_PATH_LENGTH:
        raise OmnigentError(
            f"path exceeds {MAX_PATH_LENGTH} characters", code=ErrorCode.INVALID_INPUT
        )
    if any(segment in ("", ".", "..") for segment in path[1:].split("/")):
        raise OmnigentError(
            "path may not contain empty, '.' or '..' segments", code=ErrorCode.INVALID_INPUT
        )
    if any(not (char.isalnum() or char in _PATH_PUNCTUATION) for char in path):
        raise OmnigentError(
            "path may contain only letters, digits, spaces, '-', '_', '.' and '/'",
            code=ErrorCode.INVALID_INPUT,
        )
    if any(segment != segment.strip(" ") for segment in path[1:].split("/")):
        raise OmnigentError(
            "path segments may not start or end with a space", code=ErrorCode.INVALID_INPUT
        )
    return path


def validate_path_prefix(prefix: str | None) -> str | None:
    """
    Normalize an optional listing/search prefix.

    A prefix matches whole path segments: ``"/projects"`` matches
    ``"/projects/api"`` but not ``"/projects-old/x"``.

    :param prefix: ``None``/empty for no filter, else an absolute path.
    :returns: The prefix without a trailing slash, or ``None``.
    :raises OmnigentError: ``INVALID_INPUT`` when malformed.
    """
    if prefix is None or prefix in ("", "/"):
        return None
    return validate_path(prefix.rstrip("/"))


def validate_content(content: str, description: str | None) -> None:
    """
    Enforce entry size limits.

    :param content: Entry body.
    :param description: Optional one-line summary.
    :raises OmnigentError: ``INVALID_INPUT`` when empty or over a limit.
    """
    if not isinstance(content, str) or not content.strip():
        raise OmnigentError("content is required", code=ErrorCode.INVALID_INPUT)
    if len(content.encode()) > MAX_CONTENT_BYTES:
        raise OmnigentError(
            f"content exceeds {MAX_CONTENT_BYTES} bytes", code=ErrorCode.INVALID_INPUT
        )
    if description is not None and len(description) > MAX_DESCRIPTION_LENGTH:
        raise OmnigentError(
            f"description exceeds {MAX_DESCRIPTION_LENGTH} characters",
            code=ErrorCode.INVALID_INPUT,
        )


def validate_limit(limit: int, maximum: int) -> int:
    """
    Require ``1 <= limit <= maximum``.

    :param limit: Requested page size or result count.
    :param maximum: Inclusive upper bound.
    :returns: *limit* unchanged.
    :raises OmnigentError: ``INVALID_INPUT`` when out of range.
    """
    if type(limit) is not int or not 1 <= limit <= maximum:
        raise OmnigentError(f"limit must be between 1 and {maximum}", code=ErrorCode.INVALID_INPUT)
    return limit


def path_in_prefix(path: str, prefix: str | None) -> bool:
    """
    Whether *path* is at or under *prefix* on a segment boundary.

    :param path: A stored path, e.g. ``"/projects/api/notes"``.
    :param prefix: A normalized prefix from :func:`validate_path_prefix`.
    :returns: ``True`` when there is no prefix or *path* is under it.
    """
    return prefix is None or path == prefix or path.startswith(prefix + "/")


class MemoryStore(ABC):
    """
    Abstract memory backend.

    Every method takes the ``actor`` explicitly and must call
    :func:`validate_actor` first; the workspace comes from the ambient scope.

    :cvar supports_search: Whether :meth:`search` is implemented. The server
        offers ``memory_search`` only for a backend that sets it.
    """

    supports_search: bool = False

    @abstractmethod
    def write(
        self, actor: MemoryActor, path: str, content: str, description: str | None = None
    ) -> MemoryEntry:
        """
        Create the entry at *path*, or replace it.

        :param actor: Owner of the memory.
        :param path: Absolute path, see :func:`validate_path`.
        :param content: Entry body.
        :param description: Optional one-line summary, returned with listings and
            search hits.
        :returns: The stored entry.
        """

    @abstractmethod
    def get(self, actor: MemoryActor, path: str) -> MemoryEntry | None:
        """
        Read one entry.

        :param actor: Owner of the memory.
        :param path: Absolute path.
        :returns: The entry, or ``None`` when absent.
        """

    @abstractmethod
    def list(
        self,
        actor: MemoryActor,
        path_prefix: str | None = None,
        page_token: str | None = None,
        page_size: int = DEFAULT_PAGE_SIZE,
    ) -> MemoryPage:
        """
        List entries without content, one bounded page per call.

        Paging from the first page to the last returns every entry once, in a
        stable order the backend chooses.

        :param actor: Owner of the memory.
        :param path_prefix: Only paths at or under this prefix.
        :param page_token: ``next_page_token`` of the previous page; opaque.
        :param page_size: Page size, at most :data:`MAX_PAGE_SIZE`.
        :returns: One page of entries with empty ``content``. A page may hold
            fewer than *page_size* entries while more remain.
        """

    def search(
        self,
        actor: MemoryActor,
        query: str,
        path_prefix: str | None = None,
        limit: int = DEFAULT_SEARCH_LIMIT,
    ) -> builtins.list[MemoryHit]:
        """
        Rank the actor's entries against *query*.

        Backends that set :attr:`supports_search` override this.

        :param actor: Owner of the memory.
        :param query: Free-text query.
        :param path_prefix: Only paths at or under this prefix.
        :param limit: Result count, at most :data:`MAX_SEARCH_LIMIT`.
        :returns: Hits, best first, without pagination.
        :raises OmnigentError: ``NOT_FOUND`` on a backend without search.
        """
        del actor, query, path_prefix, limit
        raise OmnigentError(MEMORY_SEARCH_UNSUPPORTED, code=ErrorCode.NOT_FOUND)

    @abstractmethod
    def delete(self, actor: MemoryActor, path: str) -> bool:
        """
        Delete one entry.

        :param actor: Owner of the memory.
        :param path: Absolute path.
        :returns: ``True`` when an entry was deleted.
        """

    def delete_many_by_id(
        self, actor: MemoryActor, entry_ids: builtins.list[str]
    ) -> builtins.list[tuple[str, Literal["deleted", "missing", "failed"]]]:
        """Delete only the actor's selected IDs in request order. Never resolve by path."""
        del actor, entry_ids
        raise OmnigentError("Memory deletion by ID is not supported", code=ErrorCode.INVALID_INPUT)

    def delete_many(
        self, actor: MemoryActor, paths: builtins.list[str]
    ) -> builtins.list[tuple[str, Literal["deleted", "missing", "failed"]]]:
        """Delete entries independently, preserving an outcome for every path."""
        results: builtins.list[tuple[str, Literal["deleted", "missing", "failed"]]] = []
        for path in paths:
            try:
                status = "deleted" if self.delete(actor, path) else "missing"
            except Exception:  # noqa: BLE001 -- a backend failure affects only this entry.
                status = "failed"
            results.append((path, status))
        return results


def create_memory_store(
    backend: str | None,
    db_uri: str,
    memory_config: object,
    *,
    schema_policy: SchemaPolicy = "create",
) -> MemoryStore:
    """
    Create the long-term memory backend.

    *backend* (e.g. from ``--memory-backend``) wins over ``memory.backend`` in
    *memory_config*; the default is :class:`SqlAlchemyMemoryStore` on *db_uri*.
    The Hindsight credential is a secret *reference* (``env:`` or
    ``keychain:``) resolved here on the server, never read from agent specs or
    sent to a sandbox::

        memory:
          backend: hindsight
          hindsight:
            api_url: https://api.hindsight.vectorize.io   # optional
            api_key: env:HINDSIGHT_API_KEY

    :param backend: ``"sqlalchemy"``, ``"hindsight"``, ``"databricks"`` or ``None``
        for the config file's choice.
    :param db_uri: The server database, used by the SQLAlchemy backend.
    :param memory_config: The config file's ``memory`` block, or ``None``.
    :param schema_policy: Schema initialization policy for the SQLAlchemy store.
    :returns: A :class:`MemoryStore`.
    :raises ValueError: On an unknown backend or malformed/incomplete config.
    :raises OmnigentError: If secret resolution or Hindsight client setup fails.
    """
    if memory_config is not None and not isinstance(memory_config, Mapping):
        raise ValueError("Invalid 'memory' section in the server config: expected a mapping.")
    config = memory_config if isinstance(memory_config, Mapping) else {}
    chosen = backend or config.get("backend") or "sqlalchemy"
    if chosen == "sqlalchemy":
        from omnigent.db.utils import schema_options
        from omnigent.stores.memory_store.sqlalchemy_store import SqlAlchemyMemoryStore

        return SqlAlchemyMemoryStore(db_uri, **schema_options(schema_policy))
    if chosen == "databricks":
        return _create_databricks_memory_store(config.get("databricks"))
    if chosen != "hindsight":
        raise ValueError(
            f"Unknown memory backend {chosen!r}; expected 'sqlalchemy', 'hindsight', "
            "or 'databricks'."
        )
    hindsight_raw = config.get("hindsight")
    if hindsight_raw is not None and not isinstance(hindsight_raw, Mapping):
        raise ValueError(
            "Invalid 'memory.hindsight' section in the server config: expected a mapping."
        )
    hindsight_config = hindsight_raw if isinstance(hindsight_raw, Mapping) else {}
    key_ref = hindsight_config.get("api_key")
    if not isinstance(key_ref, str) or not key_ref.strip():
        raise ValueError(
            "The hindsight memory backend needs memory.hindsight.api_key in the config "
            "file, as a secret reference such as 'env:HINDSIGHT_API_KEY'."
        )
    api_url = hindsight_config.get("api_url")
    if api_url is not None and not isinstance(api_url, str):
        raise ValueError("memory.hindsight.api_url must be a string.")
    from omnigent.onboarding.provider_config import resolve_secret
    from omnigent.stores.memory_store.hindsight_store import (
        HindsightMemoryStore,
        create_hindsight_client,
    )

    client = create_hindsight_client(api_url, resolve_secret(key_ref))
    return HindsightMemoryStore(client)


class _StartupRefusal(ValueError):
    """A startup message we wrote ourselves, safe to show verbatim.

    The SDK raises plain ``ValueError`` from authentication and construction with the
    token endpoint's diagnostic or raw response body, so only this subclass may bypass
    the generic connection error.
    """


def _create_databricks_memory_store(databricks_config: object) -> MemoryStore:
    """Validate the configured store and its server credential before serving requests.

    Credentials stay in Databricks SDK configuration (environment variables or a
    profile) so the config block only selects the store and optional SDK auth
    selectors; it never carries a secret.
    """
    if databricks_config is not None and not isinstance(databricks_config, Mapping):
        raise ValueError(
            "Invalid 'memory.databricks' section in the server config: expected a mapping."
        )
    config = databricks_config if isinstance(databricks_config, Mapping) else {}
    allowed = {"store_id", "namespace", "workspace_host", "profile", "auth_type"}
    if set(config) - allowed:
        raise ValueError(
            "Unrecognized field in memory.databricks. Configure credentials through "
            "Databricks SDK environment variables or profiles."
        )
    for key in ("store_id", "namespace"):
        value = config.get(key)
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"memory.databricks.{key} is required.")
    # Checked here so the SDK-facing block below owns every remaining ValueError.
    if "/" in config["store_id"] or config["store_id"] in (".", ".."):
        raise ValueError("memory.databricks.store_id must be a bare store identifier.")
    if len(config["namespace"]) > 128:
        raise ValueError("memory.databricks.namespace must be at most 128 characters.")
    for key in ("workspace_host", "profile", "auth_type"):
        value = config.get(key)
        if value is not None and (not isinstance(value, str) or not value.strip()):
            raise ValueError(f"memory.databricks.{key} must be a nonblank string.")

    from omnigent.stores.memory_store.databricks_client import DatabricksManagedMemoryClient
    from omnigent.stores.memory_store.databricks_store import DatabricksManagedMemoryStore

    try:
        from databricks.sdk.errors import NotImplemented as ApiNotImplemented

        client = DatabricksManagedMemoryClient(
            config["store_id"],
            workspace_host=config.get("workspace_host"),
            profile=config.get("profile"),
            auth_type=config.get("auth_type"),
        )
        store = DatabricksManagedMemoryStore(client, namespace=config["namespace"])
        client.get_store()
        try:
            permission = client.get_effective_permission()
        except ApiNotImplemented as exc:
            # The service answers NOT_IMPLEMENTED while store-permission APIs are off.
            raise _StartupRefusal(
                "The workspace hasn't enabled the Managed Memory store permission APIs, so the "
                "server can't verify WRITE access to the configured store."
            ) from exc
        if permission.get("permission") != "WRITE":
            raise _StartupRefusal(
                "The Managed Memory server identity needs WRITE permission "
                "on the configured store."
            )
    except _StartupRefusal:
        raise
    except ImportError as exc:
        raise ValueError(
            "The databricks memory backend requires pip install 'omnigent[databricks]'."
        ) from exc
    except Exception as exc:
        raise ValueError(
            "Cannot connect to the configured Managed Memory store. Check the workspace host, "
            "Databricks SDK server authentication, store identifier, and WRITE permission."
        ) from exc
    return store

"""Project memory in bounded beta documents, shared by people and role sessions.

Paths follow the project layout: /project/... is shared, and
/identities/<role>/... belongs to one role. Paths stay in the encrypted payload;
only their truncated SHA-256 digests are indexed. Listing and search therefore
filter pages of entries in the application rather than querying paths in SQL. Each
request reads a number of entries proportional to the results it may return, and
returns a page token to continue after the last entry it checked.
"""

from __future__ import annotations

import hashlib
import json
import logging
import posixpath
import re
import unicodedata
from collections.abc import Callable, Iterable, Mapping
from functools import partial
from typing import TYPE_CHECKING, Any, Self

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from omnigent.db.beta_factory_models import BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES
from omnigent.factory.beta.store import (
    BetaCapError,
    BetaRevisionConflictError,
    BetaStoreError,
    BetaValueTooLargeError,
    Doc,
    SqlAlchemyBetaFactoryStore,
)
from omnigent.factory.identity_store import api_identity_id
from omnigent.factory.instructions import fenced_data, inert_json, read_once_per_pass
from omnigent.factory.memory_layout import (
    PROJECT_MEMORY_ENTRY_CONVENTIONS as PROJECT_MEMORY_ENTRY_CONVENTIONS,
)
from omnigent.factory.memory_layout import (
    PROJECT_MEMORY_FOLDERS as PROJECT_MEMORY_FOLDERS,
)
from omnigent.factory.memory_layout import (
    PROJECT_MEMORY_LAYOUT as PROJECT_MEMORY_LAYOUT,
)
from omnigent.factory.memory_layout import (
    PROJECT_MEMORY_LAYOUT_HELP as PROJECT_MEMORY_LAYOUT_HELP,
)

if TYPE_CHECKING:
    from omnigent.entities import Project
    from omnigent.factory.identity_store import ProjectIdentity
    from omnigent.factory.runtime import FactoryRuntime, RoleMemoryGuidance

_logger = logging.getLogger(__name__)
MAX_PATH_BYTES = 512
MAX_TEXT_BYTES = 16 * 1024
WORKING_STATE_GUIDANCE_BYTES = 8 * 1024
MAX_HITS = 50
#: The most entries that one store call returns. The store reads one more row to see
#: whether another page follows, so each SQL LIMIT stays at 100.
SCAN_PAGE = 99
#: How many stored rows a list or search request may read for each result it may
#: return. Filters run after reading, because only path digests are indexed, so a
#: request that uses up this budget may return a short or empty page with a page token.
SCAN_FACTOR = 10
SNIPPET_CHARS = 240
#: A page token is a 16-character digest of the request's filters, followed by the
#: store cursor of the last entry checked.
MAX_TOKEN_CHARS = 80
_TOKEN = re.compile(r"([0-9a-f]{16})((?:[0-9a-f]{2}){32})")
_ROLE = re.compile(r"[a-zA-Z0-9_-]{1,64}")
_TOKEN_HELP = "The next_page_token from the previous page. Use the same filters as that page."
MEMORY_INDEX_LABEL = "PROJECT_MEMORY_INDEX"


def working_state_guidance(
    runtime: FactoryRuntime,
    project: Project,
    identity: ProjectIdentity,
    *,
    listed: Mapping[str, Doc] | None = None,
) -> str | None:
    """Frame a bounded excerpt of one role's checkpoint for its next launch.

    :param listed: Memory documents this launch already read, by key. The checkpoint is
        read by its key only when it isn't among them.
    """
    path = f"/identities/{api_identity_id(identity.id)}/working-state"
    doc = (listed or {}).get(memory_key(path))
    entry = _entry(doc) if doc is not None else ProjectMemory(runtime.beta, project.id).read(path)
    if entry is None:
        return None
    prefix = (
        "## Saved role working state\n"
        "The following checkpoint was saved in project memory by an earlier session or "
        "a person with Editor access. Check it against the current ticket board before "
        "resuming. Keep working state under about 7 KB because launch shows only the first part; "
        "put stable notes in other entries. Save progress with Factory's memory_edit for "
        "small changes, or memory_write for a rewrite, at "
        f"{path}.\n\n"
    )
    label = "ROLE_WORKING_STATE"
    framed = fenced_data(label, "Saved project memory", entry["text"])
    if len((prefix + framed).encode()) <= WORKING_STATE_GUIDANCE_BYTES:
        return prefix + framed
    ending = f"\n{label}>>>"
    notice = (
        "\n\nWorking state was truncated. Use Factory's memory_read tool at "
        f"{path} for the full entry."
    )
    budget = WORKING_STATE_GUIDANCE_BYTES - len((prefix + ending + notice).encode())
    excerpt = framed.removesuffix(ending).encode()[:budget].decode("utf-8", errors="ignore")
    return prefix + excerpt + ending + notice


def role_memory_guidance(
    runtime: FactoryRuntime, project: Project, identity: ProjectIdentity
) -> RoleMemoryGuidance:
    """A role's checkpoint, then the project's shared memory index, read once per refresh pass.

    The index page is read first, and the checkpoint comes from it when it's there. Later
    sessions in a pass reuse only the index, so they read their checkpoint by its key.
    A failed read is logged and leaves out only its own block.
    """
    from omnigent.factory.runtime import RoleMemoryGuidance

    listed: dict[str, Doc] = {}
    index = read_once_per_pass(
        ("project_memory_index", project.id),
        partial(_memory_index_or_none, runtime, project, listed),
    )
    try:
        state = working_state_guidance(runtime, project, identity, listed=listed)
    except Exception as error:  # noqa: BLE001 - A failed checkpoint must not drop the index.
        _logger.warning(
            "Couldn't read Factory working state for role %s in project %s (%s)",
            identity.id,
            project.id,
            type(error).__name__,
        )
        state = None
    return RoleMemoryGuidance(state, index)


def _memory_index_or_none(
    runtime: FactoryRuntime, project: Project, listed: dict[str, Doc]
) -> str | None:
    """The index from one page, whose documents are kept in *listed* for this launch."""
    try:
        page = runtime.beta.list_docs(project.id, "memory", limit=SCAN_PAGE)
        listed.update((doc.key, doc) for doc in page.items)
        return memory_index(page.items)
    except Exception as error:  # noqa: BLE001 - A failed index must not drop the checkpoint.
        _logger.warning(
            "Couldn't read the shared memory index for project %s (%s)",
            project.id,
            type(error).__name__,
        )
        return None


def memory_index(docs: Iterable[Doc]) -> str:
    """The suggested /project/ folders, each with the path and first line of its entries.

    *docs* is one page of up to :data:`SCAN_PAGE` memory documents, a sample in key order;
    entries outside the folders are left out, and memory_list finds the rest.
    """
    entries = sorted(
        (entry["path"], (_list_snippet(entry["text"]).splitlines() or [""])[0])
        for entry in map(_entry, docs)
        if entry is not None and entry["path"].startswith("/project/")
    )
    lines = []
    for folder, purpose in PROJECT_MEMORY_LAYOUT:
        lines.append(f"/project/{folder}: {purpose}")
        root = f"/project/{folder.partition('/')[0]}"
        lines.extend(
            f"- {inert_json(path)}: {inert_json(first_line)}"
            for path, first_line in entries
            if in_prefix(path, root)
        )
    return (
        "## Shared project memory index\n"
        "The suggested shared memory folders, each with the path and first line of the "
        f"entries saved there, from one page of up to {SCAN_PAGE} entries. Read an entry "
        "with Factory's memory_read tool before relying on it.\n\n"
        + fenced_data(MEMORY_INDEX_LABEL, "Saved project memory", "\n".join(lines))
        + "\n\nFor the rest of shared memory, use Factory's memory_list tool with "
        'path_prefix="/project".'
    )


class MemorySizeError(BetaCapError):
    """A memory exceeds its text or storage cap, reported as a conflict."""

    def __init__(self, limit: str, cap: int) -> None:
        super().__init__(limit, cap)
        self.args = (f"Memory {limit} is at most {cap:,} bytes",)


class MemoryWrite(BaseModel):
    """The path and replacement text of a memory entry."""

    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(description="Memory path under /project/ or /identities/<role>/")
    text: str = Field(
        description=(
            "Replacement text, at most 16,384 UTF-8 bytes. The stored payload must also fit "
            "16,383 bytes, including encryption overhead. A write that exceeds either limit "
            "is refused and keeps the previous entry. Prefer memory_edit for small changes. "
            "Never save secrets."
        )
    )


class MemoryNotFoundError(BetaRevisionConflictError):
    """A missing or damaged entry cannot be edited into existence."""


class MemoryMatchError(BetaRevisionConflictError):
    """An exact replacement cannot safely identify its target."""


def _edit_text_bytes(text: str) -> int:
    try:
        size = len(text.encode("utf-8"))
    except UnicodeError as exc:
        raise BetaStoreError("Memory text must be valid UTF-8") from exc
    if size > MAX_TEXT_BYTES:
        raise MemorySizeError("edit text", MAX_TEXT_BYTES)
    return size


class MemoryReplacement(BaseModel):
    """One exact replacement in the text left by the preceding edits."""

    model_config = ConfigDict(extra="forbid", strict=True, revalidate_instances="always")
    old_text: str = Field(
        min_length=1,
        max_length=MAX_TEXT_BYTES,
        description=(
            "Non-empty text to replace, at most 16,384 UTF-8 bytes. Must match the current "
            "text exactly once when this edit is applied."
        ),
    )
    new_text: str = Field(
        max_length=MAX_TEXT_BYTES,
        description="Replacement text, at most 16,384 UTF-8 bytes; empty deletes the match.",
    )

    @field_validator("old_text", "new_text")
    @classmethod
    def text_limit(cls, text: str) -> str:
        _edit_text_bytes(text)
        return text


class MemoryEdit(BaseModel):
    """Prefer memory_edit over memory_write for small changes; any failed edit refuses the call."""

    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(description="Memory path under /project/ or /identities/<role>/")
    edits: list[MemoryReplacement] = Field(
        default_factory=list,
        max_length=20,
        description=(
            "Up to 20 edits applied in order. Each old_text must match the current text "
            "exactly once. The whole call is refused if any edit fails. Prefer memory_edit "
            "over memory_write for small changes. All old_text, new_text and append_text "
            "together must fit 32,768 UTF-8 bytes."
        ),
    )
    append_text: str | None = Field(
        default=None,
        max_length=MAX_TEXT_BYTES,
        description=(
            "Text to append after all edits, at most 16,384 UTF-8 bytes. Supply at least "
            "one edit or append_text. The resulting entry must fit 16,384 UTF-8 bytes "
            "and the stored payload limit, including encryption overhead. Never save secrets."
        ),
    )

    @model_validator(mode="after")
    def request_limits(self) -> Self:
        if not self.edits and self.append_text is None:
            raise BetaStoreError("Supply at least one edit or append_text")
        size = sum(
            _edit_text_bytes(text)
            for edit in self.edits
            for text in (edit.old_text, edit.new_text)
        )
        if self.append_text is not None:
            size += _edit_text_bytes(self.append_text)
        if size > 2 * MAX_TEXT_BYTES:
            raise MemorySizeError("edit request", 2 * MAX_TEXT_BYTES)
        return self


class MemoryRead(BaseModel):
    """The path of one memory entry."""

    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(description="Memory path under /project/ or /identities/<role>/")


class MemoryList(BaseModel):
    """A page of memory paths and snippets in digest order."""

    model_config = ConfigDict(extra="forbid", strict=True)
    path_prefix: str = "/"
    page_token: str | None = Field(
        default=None, max_length=MAX_TOKEN_CHARS, description=_TOKEN_HELP
    )
    page_size: int = Field(default=50, ge=1, le=MAX_HITS)


class MemorySearch(BaseModel):
    """A bounded case-insensitive substring search of memory text."""

    model_config = ConfigDict(extra="forbid", strict=True)
    query: str = Field(min_length=1, max_length=512)
    path_prefix: str = "/"
    page_token: str | None = Field(
        default=None, max_length=MAX_TOKEN_CHARS, description=_TOKEN_HELP
    )
    limit: int = Field(default=10, ge=1, le=MAX_HITS)


def validate_path(path: str, *, prefix: bool = False) -> str:
    """Require a normalized absolute path in the shared or role layout.

    Prefixes may also name the root or the identities directory. Invalid paths
    are refused rather than silently mapping different spellings to one key.
    """
    if (
        not isinstance(path, str)
        or not path.startswith("/")
        or len(path) > MAX_PATH_BYTES
        or any(unicodedata.category(char).startswith("C") for char in path)
        or len(path.encode("utf-8")) > MAX_PATH_BYTES
        or "\\" in path
        or any(part in {".", "..", ""} for part in path.split("/")[1:])
        or unicodedata.normalize("NFC", path) != path
        or posixpath.normpath(path) != path
    ):
        if prefix and path == "/":
            return path
        raise BetaStoreError("Memory paths must be normalized absolute paths of at most 512 bytes")
    parts = path.split("/")[1:]
    if parts[0] == "project" and (prefix or len(parts) >= 2):
        return path
    if parts[0] == "identities":
        if prefix and len(parts) == 1:
            return path
        if len(parts) >= (2 if prefix else 3) and _ROLE.fullmatch(parts[1]):
            return path
    raise BetaStoreError("Memory paths start with /project/ or /identities/<role>/")


def in_prefix(path: str, prefix: str) -> bool:
    """Match whole path segments, so /project/a never matches /project/ab."""
    return prefix == "/" or path == prefix or path.startswith(prefix + "/")


def memory_key(path: str) -> str:
    """The opaque document key of an already validated path."""
    return hashlib.sha256(path.encode("utf-8")).hexdigest()[:32]


def _entry(doc: Doc) -> dict[str, str] | None:
    return _payload_entry(doc.key, doc.payload)


def _payload_entry(key: str, payload: dict[str, Any]) -> dict[str, str] | None:
    if payload.get("v") != 1:
        return None
    path, text = payload.get("path"), payload.get("text")
    if not isinstance(path, str) or not isinstance(text, str):
        return None
    try:
        validate_path(path)
        if memory_key(path) != key or len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            return None
    except (BetaStoreError, UnicodeError):
        return None
    return {"path": path, "text": text}


def _filter_digest(*filters: str) -> str:
    """A short digest of a request's operation and filters, which its page tokens carry."""
    return hashlib.sha256(json.dumps(filters).encode()).hexdigest()[:16]


def _list_snippet(text: str) -> str:
    return text[:SNIPPET_CHARS]


def _snippet(text: str, match: int) -> str:
    """Up to :data:`SNIPPET_CHARS` of *text* around a match.

    :param match: Where the match starts in the casefolded text. Casefolding can turn
        one character into several, so the offset in *text* is found by folding it one
        character at a time.
    """
    offset, folded_length = 0, 0
    for char in text:
        if folded_length >= match:
            break
        folded_length += len(char.casefold())
        offset += 1
    start = max(0, offset - SNIPPET_CHARS // 3)
    return text[start : start + SNIPPET_CHARS]


class ProjectMemory:
    """Memory operations in one project, using the beta store's gate and limits."""

    def __init__(self, store: SqlAlchemyBetaFactoryStore, project_id: str) -> None:
        self.store = store
        self.project_id = project_id

    def write(self, path: str, text: str) -> dict[str, str]:
        validate_path(path)
        try:
            size = len(text.encode("utf-8"))
        except UnicodeError as exc:
            raise BetaStoreError("Memory text must be valid UTF-8") from exc
        if size > MAX_TEXT_BYTES:
            raise MemorySizeError("text", MAX_TEXT_BYTES)
        try:
            saved = self.store.put_doc(
                self.project_id, "memory", memory_key(path), {"v": 1, "path": path, "text": text}
            )
        except BetaValueTooLargeError as exc:
            # The stored envelope also has a limit, including encryption overhead.
            raise MemorySizeError(
                "stored payload", BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES
            ) from exc
        if not saved:
            raise BetaStoreError("Memory is unavailable for this project")
        return {"path": path, "text": text}

    def edit(
        self,
        path: str,
        edits: list[MemoryReplacement] | list[dict[str, str]],
        append_text: str | None = None,
    ) -> dict[str, str | int]:
        validate_path(path)
        options = MemoryEdit.model_validate(
            {"path": path, "edits": edits, "append_text": append_text}
        )
        key = memory_key(path)

        def change(current: dict[str, Any]) -> dict[str, Any] | None:
            entry = _payload_entry(key, current)
            if entry is None:
                raise MemoryNotFoundError("Memory entry not found")
            text = entry["text"]
            for index, edit in enumerate(options.edits):
                first = text.find(edit.old_text)
                if first < 0:
                    raise MemoryMatchError(f"Memory edit {index} matched nothing")
                if text.find(edit.old_text, first + 1) >= 0:
                    raise MemoryMatchError(f"Memory edit {index} matched more than one place")
                text = text[:first] + edit.new_text + text[first + len(edit.old_text) :]
            text += options.append_text or ""
            if len(text.encode("utf-8")) > MAX_TEXT_BYTES:
                raise MemorySizeError("text", MAX_TEXT_BYTES)
            if text == entry["text"]:
                return None
            return {"v": 1, "path": path, "text": text}

        try:
            saved = self.store.update_doc(
                self.project_id,
                "memory",
                key,
                change,
                conflict_message="Memory entry not found",
                return_payload=True,
            )
        except (MemoryNotFoundError, MemoryMatchError):
            raise
        except BetaRevisionConflictError as exc:
            raise MemoryNotFoundError(str(exc)) from exc
        except BetaValueTooLargeError as exc:
            raise MemorySizeError(
                "stored payload", BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES
            ) from exc
        if saved is None:
            raise BetaStoreError("Memory is unavailable for this project")
        return {"path": path, "bytes": len(saved["text"].encode("utf-8"))}

    def read(self, path: str) -> dict[str, str] | None:
        validate_path(path)
        doc = self.store.get_doc(self.project_id, "memory", memory_key(path))
        return _entry(doc) if doc is not None else None

    def delete(self, path: str) -> bool:
        validate_path(path)
        return self.store.delete_doc(self.project_id, "memory", memory_key(path))

    def list_entries(self, options: MemoryList) -> dict[str, Any]:
        """One page of entries under a path prefix, with short snippets.

        Reads at most :data:`SCAN_FACTOR` entries for each entry the page may hold.
        """
        prefix = validate_path(options.path_prefix, prefix=True)

        def pick(entry: dict[str, str]) -> dict[str, str] | None:
            if not in_prefix(entry["path"], prefix):
                return None
            return {"path": entry["path"], "snippet": _list_snippet(entry["text"])}

        entries, token = self._scan(
            _filter_digest("list", prefix), options.page_token, options.page_size, pick
        )
        return {"entries": entries, "next_page_token": token}

    def search(self, options: MemorySearch) -> dict[str, Any]:
        """One page of entries whose text contains the query, ignoring case.

        Reads at most :data:`SCAN_FACTOR` entries for each hit the page may hold. Each
        hit has a short snippet around the first match.
        """
        prefix = validate_path(options.path_prefix, prefix=True)
        query = options.query.casefold()

        def pick(entry: dict[str, str]) -> dict[str, str] | None:
            if not in_prefix(entry["path"], prefix):
                return None
            folded = entry["text"].casefold()
            match = folded.find(query)
            if match < 0:
                return None
            return {"path": entry["path"], "snippet": _snippet(entry["text"], match)}

        hits, token = self._scan(
            _filter_digest("search", prefix, query), options.page_token, options.limit, pick
        )
        return {"hits": hits, "next_page_token": token}

    def _scan(
        self,
        digest: str,
        token: str | None,
        size: int,
        pick: Callable[[dict[str, str]], dict[str, str] | None],
    ) -> tuple[list[dict[str, str]], str | None]:
        """Read entries in key order after *token*, at most ``size * SCAN_FACTOR`` rows.

        :param digest: The digest of the request's filters, from :func:`_filter_digest`.
        :param token: The previous page's token, or ``None`` for the first page.
        :param size: The most results to return.
        :param pick: The result for a readable entry, or ``None`` to skip the entry.
        :returns: The results, and a token that continues after the last entry checked,
            or ``None`` when no entries are left. A request that reads its whole
            budget returns the results it found, possibly none, and a token.
        :raises BetaStoreError: When *token* is malformed or was issued for other filters.
        """
        after = None
        if token is not None:
            parsed = _TOKEN.fullmatch(token)
            if parsed is None:
                raise BetaStoreError("Malformed memory page token")
            if parsed[1] != digest:
                raise BetaStoreError("This memory page token was issued for other filters")
            after = parsed[2]
        results: list[dict[str, str]] = []
        budget = size * SCAN_FACTOR
        while True:
            # The store reads one row past the limit to see whether another page follows,
            # so each call uses its limit plus one row of the budget.
            limit = min(SCAN_PAGE, budget - 1)
            budget -= limit + 1
            page = self.store.list_docs(self.project_id, "memory", after=after, limit=limit)
            for doc in page.items:
                entry = _entry(doc)
                result = pick(entry) if entry is not None else None
                if result is None:
                    continue
                results.append(result)
                if len(results) == size:
                    more = doc is not page.items[-1] or page.next_cursor is not None
                    return results, (digest + doc.key.encode().hex()) if more else None
            if page.next_cursor is None:
                return results, None
            if budget < 2:
                # No budget is left for an entry and the row after it. The next request
                # starts after the last entry returned, with the row read past this page.
                return results, digest + page.next_cursor
            after = page.next_cursor

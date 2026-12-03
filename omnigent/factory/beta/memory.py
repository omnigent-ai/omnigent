"""Project memory in bounded beta documents, shared by people and role sessions.

Paths follow the project layout: /project/... is shared, and
/identities/<role>/... belongs to one role. Paths stay in the encrypted payload;
only their truncated SHA-256 digests are indexed. Listing and search therefore
filter bounded pages in the application rather than querying paths in SQL.
"""

from __future__ import annotations

import hashlib
import posixpath
import re
import unicodedata
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from omnigent.db.beta_factory_models import BETA_FACTORY_DOC_PAYLOAD_MAX_STORED_BYTES
from omnigent.factory.beta.kinds import DOC_KINDS
from omnigent.factory.beta.store import (
    BetaCapError,
    BetaStoreError,
    BetaValueTooLargeError,
    Doc,
    SqlAlchemyBetaFactoryStore,
)

MAX_PATH_BYTES = 512
MAX_TEXT_BYTES = 16 * 1024
MAX_HITS = 50
SCAN_PAGE = 100
SNIPPET_CHARS = 240
_CURSOR = re.compile(r"(?:[0-9a-f]{2}){32}")
_ROLE = re.compile(r"[a-zA-Z0-9_-]{1,64}")


class MemorySizeError(BetaCapError):
    """A memory exceeds its text or storage cap, reported as a conflict."""

    def __init__(self, limit: str, cap: int) -> None:
        super().__init__(limit, cap)
        self.args = (f"Memory {limit} is at most {cap:,} bytes",)


class MemoryWrite(BaseModel):
    """The path and replacement text of a memory entry."""

    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(description="Memory path under /project/ or /identities/<role>/")
    text: str = Field(description="Replacement text, at most 16 KB in UTF-8. Never save secrets.")


class MemoryRead(BaseModel):
    """The path of one memory entry."""

    model_config = ConfigDict(extra="forbid", strict=True)
    path: str = Field(description="Memory path under /project/ or /identities/<role>/")


class MemoryList(BaseModel):
    """A page of memory paths and snippets in digest order."""

    model_config = ConfigDict(extra="forbid", strict=True)
    path_prefix: str = "/"
    page_token: str | None = None
    page_size: int = Field(default=50, ge=1, le=MAX_HITS)


class MemorySearch(BaseModel):
    """A bounded case-insensitive substring search of memory text."""

    model_config = ConfigDict(extra="forbid", strict=True)
    query: str = Field(min_length=1, max_length=512)
    path_prefix: str = "/"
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
    payload = doc.payload
    if payload.get("v") != 1:
        return None
    path, text = payload.get("path"), payload.get("text")
    if not isinstance(path, str) or not isinstance(text, str):
        return None
    try:
        validate_path(path)
        if memory_key(path) != doc.key or len(text.encode("utf-8")) > MAX_TEXT_BYTES:
            return None
    except (BetaStoreError, UnicodeError):
        return None
    return {"path": path, "text": text}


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

    def read(self, path: str) -> dict[str, str] | None:
        validate_path(path)
        doc = self.store.get_doc(self.project_id, "memory", memory_key(path))
        return _entry(doc) if doc is not None else None

    def delete(self, path: str) -> bool:
        validate_path(path)
        return self.store.delete_doc(self.project_id, "memory", memory_key(path))

    def list_entries(self, options: MemoryList) -> dict[str, Any]:
        """Scan at most the project's cap and return a resumable, filtered page."""
        prefix = validate_path(options.path_prefix, prefix=True)
        after = options.page_token
        if after is not None and _CURSOR.fullmatch(after) is None:
            raise BetaStoreError("Malformed memory page token")
        entries: list[dict[str, str]] = []
        # list_docs uses one lookahead row. Pages of 99 keep each SQL LIMIT at 100.
        remaining = DOC_KINDS["memory"].cap
        while remaining > 0:
            page_size = min(SCAN_PAGE - 1, remaining)
            remaining -= page_size
            page = self.store.list_docs(self.project_id, "memory", after=after, limit=page_size)
            for doc in page.items:
                entry = _entry(doc)
                if entry is not None and in_prefix(entry["path"], prefix):
                    entries.append(
                        {"path": entry["path"], "snippet": entry["text"][:SNIPPET_CHARS]}
                    )
                    if len(entries) == options.page_size:
                        more = doc is not page.items[-1] or page.next_cursor is not None
                        token = doc.key.encode().hex() if more else None
                        return {"entries": entries, "next_page_token": token}
            if page.next_cursor is None:
                break
            after = page.next_cursor
        return {"entries": entries, "next_page_token": None}

    def search(self, options: MemorySearch) -> list[dict[str, str]]:
        """Search at most 1,000 entries, with at most 50 short snippets."""
        prefix = validate_path(options.path_prefix, prefix=True)
        query, after, hits = options.query.casefold(), None, []
        remaining = DOC_KINDS["memory"].cap
        while remaining > 0:
            size = min(SCAN_PAGE - 1, remaining)
            page = self.store.list_docs(self.project_id, "memory", after=after, limit=size)
            remaining -= size
            for doc in page.items:
                entry = _entry(doc)
                if entry is None or not in_prefix(entry["path"], prefix):
                    continue
                folded = entry["text"].casefold()
                if query in folded:
                    # Center the snippet on a match. Casefold can expand characters;
                    # searching the original text's prefixes preserves the offset.
                    match = folded.index(query)
                    offset, folded_length = 0, 0
                    for char in entry["text"]:
                        if folded_length >= match:
                            break
                        folded_length += len(char.casefold())
                        offset += 1
                    start = max(0, offset - SNIPPET_CHARS // 3)
                    hits.append(
                        {
                            "path": entry["path"],
                            "snippet": entry["text"][start : start + SNIPPET_CHARS],
                        }
                    )
                    if len(hits) == options.limit:
                        return hits
            if page.next_cursor is None:
                break
            after = page.next_cursor
        return hits

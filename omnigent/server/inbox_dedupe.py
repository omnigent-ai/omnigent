"""Duplicate detection for Inbox items.

Agents re-read the same history on every run, so a suggestion would repeat
until the user acts on it. The server builds a versioned key from an item's
``kind``, canonical primary link, and ``topic``, and :func:`find_duplicate` is
the only place that decides whether a post repeats an existing item. Versioned
keys support duplicate matching across formula migrations; each decision is
logged with its key.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlsplit

from omnigent.entities import InboxItem
from omnigent.entities.session_resources import terminal_resource_id
from omnigent.stores.inbox_item_store import SERVER_CARD_KEY_PREFIX, InboxItemStore

_logger = logging.getLogger(__name__)

CURRENT_KEY_VERSION = "v1"
# Older versions still checked while their stored keys are being backfilled.
LEGACY_KEY_VERSIONS: tuple[str, ...] = ()

_DEFAULT_PORTS = {"http": 80, "https": 443}
# Longest canonical link the ``primary_link`` column stores.
MAX_CANONICAL_LINK_CHARS = 2048

_GITHUB_PULL_PATH = re.compile(r"^/([^/]+)/([^/]+)/pull/(\d+)(?:/.*)?$")
# A session reference is a conversation id: 32 hex digits, also accepted in
# the dashed UUID spelling. The Inbox renders it as an in-app link, never as a URL.
_SESSION_ID = re.compile(
    r"^[0-9a-fA-F]{32}$|^[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$"
)
_TOPIC_SEPARATORS = re.compile(r"[\s_]+")


@dataclass(frozen=True)
class DedupeInputs:
    """The fields a duplicate key is built from.

    :param kind: ``"followup"``, ``"info"``, or ``"reminder"``.
    :param primary_link: Canonical primary link, or ``None``.
    :param topic: Normalized topic slug.
    """

    kind: str
    primary_link: str | None
    topic: str


@dataclass(frozen=True)
class DuplicateMatch:
    """Result of :func:`find_duplicate`.

    :param existing: The item the post repeats, or ``None`` if it is new.
    :param expired: An expired item holding the post's key, which the new
        item replaces; ``None`` if there is none.
    """

    existing: InboxItem | None
    expired: InboxItem | None = None


def normalize_topic(topic: str) -> str:
    """Lowercase *topic*, trim it, and join words with hyphens."""
    return _TOPIC_SEPARATORS.sub("-", topic.strip().lower()).strip("-")


class InvalidLinkError(ValueError):
    """Raised when a link cannot be reduced to a canonical form the server stores."""


def canonical_link(link: Mapping[str, Any]) -> str | None:
    """Return one stable string for a link, so spellings of the same target match.

    Sessions become ``session:<id>`` with the bare hex conversation id, and a
    session's named terminal ``terminal:<id>/<terminal resource id>``. GitHub
    pull request URLs keep only
    ``github.com/<owner>/<repo>/pull/<n>``, dropping subpages such as
    ``/files``. Other URLs drop the scheme, fragment, trailing slash, and the
    scheme's default port, and lowercase the host.

    :param link: A link with ``type`` and ``ref``; a ``terminal`` link also has
        ``terminal`` and ``terminal_session``.
    :returns: The canonical form, or ``None`` when ``ref`` is empty.
    :raises InvalidLinkError: If a session or terminal ``ref`` is not a
        conversation id, if a terminal link lacks its terminal name or session, if
        a web ``ref`` is not an http(s) URL with a host and no user name or
        password, or if the canonical form is longer than
        :data:`MAX_CANONICAL_LINK_CHARS`.
    """
    ref = str(link.get("ref") or "").strip()
    if not ref:
        return None
    if link.get("type") == "session":
        if _SESSION_ID.match(ref) is None:
            raise InvalidLinkError("session links must name a conversation id")
        canonical = f"session:{ref.replace('-', '').lower()}"
    elif link.get("type") == "terminal":
        if _SESSION_ID.match(ref) is None:
            raise InvalidLinkError("terminal links must name a conversation id")
        terminal = str(link.get("terminal") or "").strip()
        terminal_session = str(link.get("terminal_session") or "").strip()
        if not terminal or not terminal_session:
            raise InvalidLinkError("terminal links must name a terminal and its session")
        resource_id = terminal_resource_id(terminal, terminal_session)
        canonical = f"terminal:{ref.replace('-', '').lower()}/{resource_id}"
    else:
        try:
            parts = urlsplit(ref)
            host = (parts.hostname or "").lower()
            port = parts.port
        except ValueError as exc:
            raise InvalidLinkError(f"invalid link: {exc}") from exc
        # The stored ref is what the Inbox renders, so it must itself be a plain
        # web URL: an explicit http(s) scheme, a host, and no credentials.
        if parts.scheme.lower() not in _DEFAULT_PORTS or not host:
            raise InvalidLinkError("links must be http or https URLs with a host")
        if parts.username is not None or parts.password is not None:
            raise InvalidLinkError("links must not carry a user name or password")
        if host == "www.github.com":
            host = "github.com"
        path = parts.path.rstrip("/")
        match = _GITHUB_PULL_PATH.match(path) if host == "github.com" else None
        if match is not None:
            owner, repo, number = match.groups()
            canonical = f"github.com/{owner.lower()}/{repo.lower()}/pull/{number}"
        else:
            query = f"?{parts.query}" if parts.query else ""
            # A port other than the scheme's default names a different service.
            default_port = _DEFAULT_PORTS[parts.scheme.lower()]
            # urlsplit drops an IPv6 host's brackets; restore them so a port stays distinct.
            bracketed = f"[{host}]" if ":" in host else host
            netloc = bracketed if port in (None, default_port) else f"{bracketed}:{port}"
            canonical = f"{netloc}{path}{query}"
    if len(canonical) > MAX_CANONICAL_LINK_CHARS:
        raise InvalidLinkError("link is too long")
    return canonical


def _key_v1(inputs: DedupeInputs) -> str:
    # A JSON array keeps component boundaries unambiguous.
    material = json.dumps([inputs.kind, inputs.primary_link, inputs.topic])
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


_KEY_FORMULAS: dict[str, Callable[[DedupeInputs], str]] = {"v1": _key_v1}


def dedupe_key(inputs: DedupeInputs, version: str = CURRENT_KEY_VERSION) -> str:
    """Return the versioned key for *inputs*, e.g. ``"v1:3f2a..."``."""
    return f"{version}:{_KEY_FORMULAS[version](inputs)}"


def server_card_key(inputs: DedupeInputs) -> str:
    """The key for a card the server posts itself, which its session's cap never refuses."""
    return f"{SERVER_CARD_KEY_PREFIX}{dedupe_key(inputs)}"


def find_duplicate(
    store: InboxItemStore,
    user_id: str,
    inputs: DedupeInputs,
    *,
    now: int,
) -> DuplicateMatch:
    """Decide whether a post repeats one of the owner's items.

    A match suppresses the post permanently, including after the user
    dismissed or rated the item, unless the item's ``expires_at`` has passed;
    then the post creates a fresh item that replaces the expired one.

    :param store: The owner's Inbox item store.
    :param user_id: The owner.
    :param inputs: The post's key inputs.
    :param now: Current epoch seconds.
    """
    for version in (CURRENT_KEY_VERSION, *LEGACY_KEY_VERSIONS):
        existing = store.get_by_dedupe_key(user_id, dedupe_key(inputs, version))
        if existing is None:
            continue
        if existing.expires_at is not None and existing.expires_at <= now:
            return DuplicateMatch(existing=None, expired=existing)
        return DuplicateMatch(existing=existing)
    return DuplicateMatch(existing=None)


def log_post_decision(inputs: DedupeInputs, match: DuplicateMatch) -> None:
    """Log a post's key and outcome so a new formula can be evaluated against them.

    The primary link itself is not logged, since an agent may post a link
    whose query string carries credentials; its host is enough to group posts.
    """
    link_host = (inputs.primary_link or "").split("/", 1)[0].split("?", 1)[0] or None
    _logger.info(
        "inbox item duplicate check",
        extra={
            "inbox_dedupe_key": dedupe_key(inputs),
            "inbox_dedupe_kind": inputs.kind,
            "inbox_dedupe_link_host": link_host,
            "inbox_dedupe_topic": inputs.topic,
            "inbox_dedupe_matched_item": match.existing.id if match.existing else None,
            "inbox_dedupe_replaced_expired": match.expired.id if match.expired else None,
        },
    )

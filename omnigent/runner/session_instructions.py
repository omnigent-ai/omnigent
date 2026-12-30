"""Keeps the session instructions the server last sent for each session on this runner.

Every session-init envelope updates the saved text, so each native launch of a
session adds the same text. That includes the first launch, a terminal re-created
from the Terminal view or after it was closed for being idle, and a launch started
by a turn when the session has no terminal yet. An envelope with ``""`` clears the
saved text. An envelope without the field leaves it as it was; the server leaves
the field out when it could not read a provider. The framework skills the server
offers a session (``session_skills``) are kept the same way.
Processes without a launch record after a runner restart wait until their next launch.
Unknown removals are not announced, avoiding removal notices for non-Factory sessions.
Terminal-only users receive edits on the next routed message or relaunch.
An update read by a prompt that a policy or routing hook then blocks arrives with the
next change, or at the session's next launch.
"""

from __future__ import annotations

import itertools
import threading
from collections.abc import Mapping
from pathlib import Path

import cachetools

from omnigent.harness_aliases import canonicalize_harness
from omnigent.runtime.project_instructions_notice import (
    compose_project_instructions_update,
    deliver_claude_instructions_update,
)
from omnigent.stores.conversation_store import (
    PROJECT_IDENTITY_LABEL_KEY,
    auto_compact_window_from_labels,
)

_latest: dict[str, str] = {}
_latest_sdk: dict[str, str] = {}
_latest_skills: dict[str, frozenset[str]] = {}
_latest_window: dict[str, int] = {}
_given: dict[str, str | None] = {}
# Marks a session whose last delivery attempt failed, so the next turn always retries.
_UNRESOLVED = object()
_pending: dict[str, object] = {}
_retired: set[str] = set()


def remember_session_instructions(session_id: str, text: str | None) -> None:
    """Save *text* from the session's latest init envelope.

    ``""`` clears the saved text. ``None`` means the envelope had no such field,
    and leaves the saved text as it is.
    """
    if text is None:
        return
    _latest[session_id] = text


def remember_sdk_session_instructions(
    session_id: str, text: str | None, *, session_instructions: str | None
) -> None:
    """Save the part of the init's *session_instructions* that claude-sdk adds.

    It changes only with the whole text: an envelope without *session_instructions*
    keeps it, and one with them but without *text*, as from an older server, clears it.
    """
    if session_instructions is None:
        return
    if text:
        _latest_sdk[session_id] = text
    else:
        _latest_sdk.pop(session_id, None)


def remember_session_skills(session_id: str, names: list[str] | None) -> None:
    """Save the framework skills the session's latest init envelope offers it.

    ``[]`` clears them. ``None`` means the envelope had no such field, and leaves
    them as they are.
    """
    if names is None:
        return
    if names:
        _latest_skills[session_id] = frozenset(names)
    else:
        _latest_skills.pop(session_id, None)


def remember_auto_compact_window(session_id: str, labels: Mapping[str, str]) -> None:
    """Save the automation window the session's latest init envelope carries.

    A role session's window is not saved: only an automation session's is sent to
    claude-sdk. An envelope without a window clears it.
    """
    window = (
        None if PROJECT_IDENTITY_LABEL_KEY in labels else auto_compact_window_from_labels(labels)
    )
    if window is None:
        _latest_window.pop(session_id, None)
    else:
        _latest_window[session_id] = window


def latest_auto_compact_window(session_id: str | None) -> int | None:
    """The automation window the session's latest init carries, read at its next spawn."""
    return _latest_window.get(session_id) if session_id is not None else None


def forget_session_instructions(session_id: str) -> None:
    """Remove the saved text and skills of a deleted session."""
    _latest.pop(session_id, None)
    _latest_sdk.pop(session_id, None)
    _latest_skills.pop(session_id, None)
    _latest_window.pop(session_id, None)
    _given.pop(session_id, None)
    _pending.pop(session_id, None)
    _retired.discard(session_id)


def latest_session_instructions(session_id: str) -> str | None:
    """Return the saved text that each native launch of *session_id* adds, or ``None``."""
    return _latest.get(session_id) or None


def claude_sdk_session_instructions(harness: str | None, session_id: str) -> tuple[str, ...]:
    """The saved text a claude-sdk session adds to its instructions, read as its client starts.

    Other harnesses get none here; native launches add the whole saved text themselves.
    """
    if canonicalize_harness(harness) != "claude-sdk":
        return ()
    text = _latest_sdk.get(session_id)
    return (text,) if text else ()


def latest_session_skills(session_id: str) -> frozenset[str]:
    """Return the framework skills the server last offered *session_id*, or none."""
    return _latest_skills.get(session_id, frozenset())


def restore_publication_authority(session_id: str) -> None:
    """Allow instruction updates after a session's Claude terminal launches successfully."""
    _retired.discard(session_id)


def remember_given_instructions(session_id: str, text: str | None) -> None:
    """Record launch or completed delivery text, kept until the session is deleted."""
    _given[session_id] = text
    _pending.pop(session_id, None)


def transfer_session_instructions(source_session_id: str, target_session_id: str) -> None:
    """Carry the launch record when the same Claude process changes sessions."""
    _retired.add(source_session_id)
    _retired.discard(target_session_id)
    if target_session_id not in _latest and source_session_id in _latest:
        _latest[target_session_id] = _latest[source_session_id]
    if source_session_id in _given:
        pending_known = source_session_id in _pending
        pending = _pending.get(source_session_id)
        remember_given_instructions(target_session_id, _given[source_session_id])
        if pending_known:
            _pending[target_session_id] = pending
    else:
        _given.pop(target_session_id, None)
        _pending.pop(target_session_id, None)


def session_instructions_update(session_id: str) -> str | None:
    """Return changed text only for a process this runner knows has the hidden hook."""
    if session_id not in _given:
        return None
    current = latest_session_instructions(session_id)
    # A cancelled turn may have consumed an edit that has since been reverted.
    if current == _given[session_id] and current == _pending.get(session_id, current):
        return None
    return compose_project_instructions_update(current)


def remember_pending_instructions(session_id: str, text: str | None) -> None:
    """Record the text a completed write put in a session's hidden context files.

    Does nothing once a relaunch or another attempt has replaced the unresolved mark.
    """
    if _pending.get(session_id) is _UNRESOLVED:
        _pending[session_id] = text


def mark_delivery_unresolved(session_id: str) -> None:
    """Mark a session's hidden-context write unresolved until it returns, so a retry runs."""
    if session_id in _given:
        _pending[session_id] = _UNRESOLVED


_publications = itertools.count(1)
# Newest publication accepted for each bridge dir. Sessions that share a bridge after a Claude
# /clear or /fork write in claim order. Capped like other runner caches; evicting a long-idle
# bridge only reopens that ordering for it.
_written: cachetools.LRUCache[Path, int] = cachetools.LRUCache(maxsize=4096)
_write_lock = threading.Lock()


def claim_instructions_publication(session_id: str | None = None) -> int:
    """Order a publication before its write leaves for a thread; retired sessions get zero."""
    if session_id in _retired:
        return 0
    return next(_publications)


def deliver_in_claim_order(bridge_dir: Path, text: str | None, *, publication: int) -> None:
    """Write *text* to *bridge_dir* unless a later-claimed publication was accepted there."""
    with _write_lock:
        if _written.get(bridge_dir, 0) > publication:
            return
        # Accepted before the writes, so a failed write still fences older publications.
        _written[bridge_dir] = publication
        deliver_claude_instructions_update(bridge_dir, text)


def advance_publication_barrier(bridge_dir: Path, *, publication: int) -> None:
    """Make every publication claimed before *publication* skip writing *bridge_dir*.

    Called before a relaunch clears the bridge's files and when it records the launch.
    """
    with _write_lock:
        _written[bridge_dir] = max(_written.get(bridge_dir, 0), publication)

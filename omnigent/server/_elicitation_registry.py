"""In-process registries of pending harness-side elicitations.

The sessions route uses these to bridge a client-issued elicitation
verdict (PATCH on the session) to the in-flight Future an upstream
caller is awaiting. Keyed by ``elicitation_id`` — but harness-supplied
ids are deterministic (derived from the session and request), and
imported sessions share a ``conversation_id`` across workspaces, so the
key is namespaced by workspace to keep one tenant's verdict from
resolving another's parked Future.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any

from omnigent.db.workspace_cache import WorkspaceScopedCache
from omnigent.server.schemas import ElicitationResult

_harness_elicitation_registry: WorkspaceScopedCache[str, asyncio.Future[ElicitationResult]] = (
    WorkspaceScopedCache()
)

# Maps ``elicitation_id`` to the conversation id that issued it, so
# the PATCH handler can verify the caller owns the elicitation
# before resolving the Future.
_harness_elicitation_owners: WorkspaceScopedCache[str, str] = WorkspaceScopedCache()


@dataclass
class _ParkedHarnessElicitation:
    """
    Per-elicitation state used to resolve a prompt that was answered in
    the native terminal rather than the web UI.

    Lives alongside the legacy ``_harness_elicitation_registry`` /
    ``_harness_elicitation_owners`` entries (same ``elicitation_id``);
    those keep backing the web-verdict path and the ownership check
    untouched, while this carries the extra state the terminal-resolved
    fast path needs.

    :param session_id: Conversation id that issued the prompt, e.g.
        ``"conv_abc123"`` (mirrors the ``_harness_elicitation_owners``
        entry; kept here so the correlation helper is self-contained).
    :param tool_name: Gated tool name from the harness hook, e.g.
        ``"Bash"``. ``None`` when the harness supplied none (e.g. a
        Codex elicitation), which disables tool-correlated resolution.
    :param tool_input: Gated tool input the prompt was raised for, e.g.
        ``{"command": "rm -rf x"}``. ``None`` when not supplied.
    :param resolved_elsewhere: Set when a mirrored tool result for the
        SAME gated tool proves the prompt was already answered in the
        native terminal, so the parked hook long-poll returns promptly
        instead of blocking until its timeout. This positive,
        application-level signal is needed because
        ``request.is_disconnected()`` does not fire promptly behind the
        Databricks Apps proxy's idle-connection heartbeats.
    :param request_fingerprint: Digest of the elicitation's request
        params, e.g. a sha256 hex string. Copied onto a verdict
        tombstone written while this waiter may be a zombie, so a
        re-park only adopts the verdict for the SAME logical question
        (harness ids can be reused across distinct requests). ``None``
        when the caller supplied no params to fingerprint.
    :param expired: Set with ``resolved_elsewhere`` when the session's
        runner was stopped, so the card reads as unanswered rather than
        answered in the terminal.
    """

    session_id: str
    tool_name: str | None
    tool_input: dict[str, Any] | None
    resolved_elsewhere: asyncio.Event
    request_fingerprint: str | None = None
    expired: bool = False


@dataclass(frozen=True)
class _SeveredHarnessElicitation:
    """
    A severed hook wait whose card is waiting out the re-park grace.

    :param session_id: Omnigent session id that owns the card, e.g.
        ``"conv_abc123"``.
    :param clear_task: Task that clears the card when the grace ends.
    :param native_delivery_attempt: Native delivery attempt the clear may
        expire, or ``None`` when the card has no native delivery.
    """

    session_id: str
    clear_task: asyncio.Task[None]
    native_delivery_attempt: str | None = None


@dataclass(frozen=True)
class _PreResolvedHarnessElicitation:
    """
    Tombstone for a harness elicitation resolved before hook registration.

    ``result`` distinguishes the two producers: a web verdict that
    arrived while no wait was parked (a re-park returns it), vs ``None``
    from ``external_elicitation_resolved`` — the terminal already
    answered, so a re-park fail-asks.

    :param session_id: Omnigent session id that issued the resolution, e.g.
        ``"conv_abc123"``.
    :param created_at: Wall-clock timestamp from ``time.time()``, e.g.
        ``1710000000.0``.
    :param result: Web verdict to hand a re-parking hook, e.g.
        ``ElicitationResult(action="accept")``, or ``None`` for a
        terminal-side resolution.
    :param request_fingerprint: Digest of the request params the verdict
        answered, copied from the parked waiter when the resolve found
        one still registered (or digested from the pending prompt on the
        nothing-parked gap path). A re-park adopts a verdict-carrying
        tombstone only when its own params produce the same digest, so a
        LATER, different question that reuses the same harness id
        (harness request ids recur) can never inherit a stale approval.
        ``None`` when the producer had no params to fingerprint; a
        verdict-carrying tombstone without a fingerprint fails closed at
        consume time (dropped, prompt re-published) rather than falling
        back to adopt-by-id, except for a per-prompt Claude hook id
        re-parked within a short window.
    :param expired_on_runner_crash: Reject late user verdicts for an MCP
        prompt cancelled when its runner crashed.
    """

    session_id: str
    created_at: float
    result: ElicitationResult | None = None
    request_fingerprint: str | None = None
    expired_on_runner_crash: bool = False


# Maps ``elicitation_id`` to its parked-elicitation state. Populated
# while a harness hook long-poll is parked; popped when it returns.
_harness_parked_elicitations: WorkspaceScopedCache[str, _ParkedHarnessElicitation] = (
    WorkspaceScopedCache()
)

# Maps deterministic ``elicitation_id`` values to the session that
# resolved them before the harness hook registered its parked wait. The
# hook consumes the tombstone at registration time, which closes the
# race between a native client answering instantly and the Omnigent hook
# request reaching this process.
_harness_pre_resolved_elicitations: WorkspaceScopedCache[str, _PreResolvedHarnessElicitation] = (
    WorkspaceScopedCache()
)

# Maps the ``elicitation_id`` of a severed hook wait to its pending card clear,
# so a stopped runner's prompts can expire without waiting out the grace.
_harness_severed_elicitations: WorkspaceScopedCache[str, _SeveredHarnessElicitation] = (
    WorkspaceScopedCache()
)


def reset_for_tests() -> None:
    """
    Clear every elicitation registry. For test isolation only.

    The registries are module-global and keyed by
    ``elicitation_id``, so entries left behind by one test (a severed
    long-poll, an unresolved prompt, a pre-resolved tombstone) are
    visible to every later test in the same worker process. Mirrors
    :func:`omnigent.runtime.pending_elicitations.reset_for_tests`.
    Not for production callers.
    """
    _harness_elicitation_registry.clear()
    _harness_elicitation_owners.clear()
    _harness_parked_elicitations.clear()
    _harness_pre_resolved_elicitations.clear()
    _harness_severed_elicitations.clear()


__all__ = [
    "_ParkedHarnessElicitation",
    "_PreResolvedHarnessElicitation",
    "_SeveredHarnessElicitation",
    "_harness_elicitation_owners",
    "_harness_elicitation_registry",
    "_harness_parked_elicitations",
    "_harness_pre_resolved_elicitations",
    "_harness_severed_elicitations",
]

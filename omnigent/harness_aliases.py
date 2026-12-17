"""Shared harness-name alias helpers.

Keep user-facing shorthand spellings at the edges while the rest of
Omnigent continues to use canonical harness identifiers internally.
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from omnigent.harness_plugins import harness_aliases, native_harnesses

if TYPE_CHECKING:
    from omnigent.entities import Conversation
    from omnigent.spec import AgentSpec

HARNESS_ALIASES: dict[str, str] = harness_aliases()

# Canonical native-CLI harness spellings. These harnesses type messages into
# a resident terminal process and mirror their transcript back to Omnigent, so
# the runner must not replay Omnigent history or treat a completed queue call
# as a full in-process model turn. ``AgentSpec.harness_kind`` returns these
# canonical spellings for native agents, so no executor-type aliasing is needed
# here.
NATIVE_HARNESSES: frozenset[str] = native_harnesses()


def session_harness(conversation: Conversation | None, spec: AgentSpec | None) -> str | None:
    """Resolve wrapper, session override, then the effective (possibly child) spec."""
    from omnigent._wrapper_labels import WRAPPER_LABEL_KEY
    from omnigent.native.native_coding_agents import native_coding_agent_for_wrapper_label

    if conversation is not None:
        wrapper = native_coding_agent_for_wrapper_label(conversation.labels.get(WRAPPER_LABEL_KEY))
        if wrapper is not None:
            return wrapper.harness
        if conversation.harness_override:
            return conversation.harness_override
    return spec.executor.harness_kind if spec is not None else None


def canonicalize_harness(harness: str | None) -> str | None:
    """Return the canonical harness identifier for *harness*.

    Unknown names are returned unchanged so callers can still produce
    their normal validation error messages.
    """
    if harness is None:
        return None
    # Namespaced generic-ACP ids (``acp:<slug>``) canonicalize to the base
    # ``acp`` harness for identity / validity / module resolution / model-family
    # checks. The ``<slug>`` selecting the concrete agent is carried separately in
    # the spec's ``executor.config`` and read by ``_build_acp_spawn_env``.
    if harness.startswith("acp:"):
        return "acp"
    return HARNESS_ALIASES.get(harness, harness)


def is_claude_sdk_harness_name(harness: str | None) -> bool:
    """Return ``True`` for the canonical Claude SDK harness and aliases."""
    return canonicalize_harness(harness) == "claude-sdk"


def is_native_harness(harness: str | None) -> bool:
    """Return whether *harness* is a native CLI harness.

    Native harnesses boot a vendor TUI in a terminal and route user messages
    into that running process. Accepts the canonical native spellings that
    :attr:`AgentSpec.harness_kind` returns plus their reversed aliases.

    :param harness: A harness id, e.g. ``"codex-native"`` or ``"claude_sdk"``;
        ``None`` returns ``False``.
    :returns: ``True`` for a native CLI harness, else ``False``.
    """
    if harness is None:
        return False
    return (canonicalize_harness(harness) or harness) in NATIVE_HARNESSES


def hosts_repl_terminal(harness: str | None) -> bool:
    """Return whether a session on *harness* gets the hosted ``omnigent attach`` terminal.

    That terminal backs the web UI's Terminal view for SDK harnesses. Native harnesses
    run their own CLI in a terminal instead. Genie has no TUI of its own yet, so its
    Terminal view would show Omnigent's REPL rather than Genie.

    :param harness: A harness id, e.g. ``"claude-sdk"`` or ``"genie"``; ``None``
        returns ``True``, as for any SDK harness.
    :returns: ``False`` for native harnesses and genie, else ``True``.
    """
    return not is_native_harness(harness) and canonicalize_harness(harness) != "genie"


def harness_account_key(harness: str | None) -> str | None:
    """Return the account-metadata family shared by a harness and its aliases."""
    canonical = canonicalize_harness(harness)
    if canonical in {"claude", "claude-sdk", "claude-native"}:
        return "claude"
    if canonical in {"codex", "codex-native"}:
        return "codex"
    if canonical in {"pi", "pi-native"}:
        return "pi"
    if canonical in {"opencode", "opencode-native"}:
        return "opencode"
    return None


def native_terminal_name(harness: str | None) -> str | None:
    """Return the tmux terminal short-name a native harness runs its CLI in.

    Native CLI panes are keyed ``(conversation_id, <short-name>, "main")`` in the
    terminal registry, where the short name is the canonical native harness id
    with the ``-native`` suffix dropped — e.g. ``"claude-native"`` -> ``"claude"``,
    ``"native-codex"`` -> ``"codex"``, ``"opencode-native"`` -> ``"opencode"``.

    :param harness: A harness id (canonical or reversed alias), e.g.
        ``"cursor-native"``; ``None`` or a non-native harness returns ``None``.
    :returns: The terminal short-name, e.g. ``"cursor"``, or ``None`` when
        *harness* is not a native CLI harness.
    """
    if harness is None or not is_native_harness(harness):
        return None
    canonical = canonicalize_harness(harness) or harness
    # Canonical native ids are ``<name>-native``; some accepted aliases keep the
    # reversed ``native-<name>`` spelling (not all are folded by
    # ``canonicalize_harness``), so strip either affix.
    return canonical.removesuffix("-native").removeprefix("native-")

"""Vendor extension seam for the generic ACP executor.

The Agent Client Protocol leaves the interesting capabilities unspecified —
sub-agents, permission-option semantics, hook surfaces — so agents fill those
gaps in their own dialects. :class:`AcpExtension` is the single seam where such
vendor behavior attaches to :class:`~omnigent.inner.acp_executor.AcpExecutor`,
which keeps the executor protocol-pure: it reads only ACP-standard fields plus
whatever an extension hands it.

An extension is **composed at the harness boundary, not discovered**. A vendor's
harness wrap passes its extension to the shared ACP wrap
(:func:`omnigent.inner.acp_harness.create_app`); the generic ``acp`` harness and
every other builtin ACP row run with :data:`NO_ACP_EXTENSION` and behave exactly
as they did before any extension existed. There is no registry to consult and no
harness-name branch anywhere in the generic path.

That composition is what keeps a vendor liftable. Everything vendor-specific is
one package plus one ``create_app()`` — the same shape as a community harness
plugin under ``omnigent.community.harness.<name>`` — so moving a vendor out of
core is a directory move plus an entry point, not a rewrite. See
an extension is composed from a name plus its sources.

**Adding a capability is additive**: give :class:`AcpExtension` a field with a
neutral default, read it at the one place in the executor where it applies, and
populate it from the vendor's extension. Everything that doesn't set it is
unaffected.

The live candidate is ``initialize``-time client capabilities. Devin reports
sub-agents unconditionally, but Claude Code's ACP bridge gates its nested
transcript on the client opting in with
``clientCapabilities._meta["subagent-transcript"] = true`` and then relates
nested updates via ``_meta.claudeCode.parentToolUseId``. Supporting that dialect
therefore needs an extension to contribute handshake fields, not just read
frames — an ``initialize`` capability contribution alongside
:attr:`AcpExtension.subagent_sources`. Others: filtering which permission
options reach the approval card (an agent may offer "switch to bypass mode"),
resolving a vendor ``_meta`` tool name when the protocol's ``title`` is absent,
and vendor-specific tool-gating hooks.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

from omnigent.inner.acp_subagents import AcpSubAgentSource

if TYPE_CHECKING:
    from omnigent.inner.acp_executor import AcpAgentConfig
    from omnigent.inner.executor import Message


@dataclass(frozen=True)
class AcpPermissionStance:
    """How a vendor's permission modes map onto its session modes and its requests.

    :param session_modes: Omnigent mode -> the agent's own session mode id, sent with
        ``session/set_mode`` when ``session/new`` advertises that id.
    :param read_tool_names: The agent's names for tools that only read, allowed in every
        mode the stance serves when the request has no kind. ACP's ``read``, ``search``
        and ``think`` kinds count too.
    :param auto_edit_modes: Omnigent modes that also allow requests of kind ``edit`` whose
        every target lies inside the session's cwd and outside ``.git``.
    :param edit_path_arguments: The agent's ``rawInput`` keys naming the file an edit
        writes, e.g. ``"TargetFile"``, checked beside ACP's ``locations``.
    """

    session_modes: Mapping[str, str] = field(default_factory=dict)
    read_tool_names: frozenset[str] = frozenset()
    auto_edit_modes: frozenset[str] = frozenset()
    edit_path_arguments: frozenset[str] = frozenset()


@dataclass(frozen=True)
class AcpExtension:
    """Vendor behavior layered onto the generic ACP executor.

    :param name: The vendor this extension speaks for, e.g. ``"devin"``. Used in
        logs and to identify the extension in tests; never matched against a
        harness id to select behavior (the harness wrap does the selecting).
    :param subagent_sources: Dialects that recognize this vendor's sub-agent
        lifecycle reporting (see :mod:`omnigent.inner.acp_subagents`). Empty —
        the default — means the executor does no sub-agent scanning at all.
    :param configure: Adjusts the agent config before the executor is built, e.g.
        to resolve the vendor's credentials into ``spawn_env`` or wrap the command.
    :param system_prompt_meta: Given the ``initialize`` result and the system
        prompt, returns the ``session/new`` ``_meta`` that carries the prompt, or
        ``None`` to fold it into the first user turn as usual.
    :param delegate_fs_writes: Whether to offer ``fs.writeTextFile`` when file
        access is delegated. Some agents switch edits to whole-file writes when
        it is offered.
    :param turn_error_text: Given an ``agent_message_chunk`` text, returns an error
        message when the agent reports a failed turn as message text instead of
        a JSON-RPC error, else ``None``.
    :param strict_model_selection: Fail the turn when the agent rejects a model
        selection, instead of answering on the model it already has.
    :param steers_with_prompt: Given the ``initialize`` result, returns whether a
        ``session/prompt`` sent during a running turn steers that turn. Off by
        default, so a mid-turn message waits for the next turn.
    :param permission_stance: Which permission modes the vendor serves and what the
        client answers without asking. ``None`` (the default) keeps the protocol-only
        behavior: approval cards unless ``bypassPermissions``.
    :param history_handoff: Given a fresh session's earlier messages (tool calls and
        results included), the Omnigent tool names the turn exposes and the Omnigent
        session id (or ``None``), returns them as one Markdown document. It is sent as an
        embedded resource when the agent accepts ``embeddedContext``, else as a text block
        before the new message. ``None`` (the default) replays a plain transcript without
        tool history.
    """

    name: str
    subagent_sources: tuple[AcpSubAgentSource, ...] = field(default=())
    configure: Callable[[AcpAgentConfig], AcpAgentConfig] | None = None
    system_prompt_meta: Callable[[Mapping[str, object], str], dict[str, object] | None] | None = (
        None
    )
    delegate_fs_writes: bool = True
    turn_error_text: Callable[[str], str | None] | None = None
    strict_model_selection: bool = False
    steers_with_prompt: Callable[[Mapping[str, object]], bool] | None = None
    permission_stance: AcpPermissionStance | None = None
    history_handoff: Callable[[Sequence[Message], frozenset[str], str | None], str] | None = None

    @property
    def surfaces_subagents(self) -> bool:
        """Whether this vendor's sub-agents become Omnigent child sessions.

        The source of truth for the harness's declared ``subagents`` capability,
        so the capability matrix cannot drift from what the code actually does.
        """
        return bool(self.subagent_sources)


# The generic ACP harness and every builtin ACP CLI row that declares no vendor
# behavior. Reads as "protocol only".
NO_ACP_EXTENSION = AcpExtension(name="acp")

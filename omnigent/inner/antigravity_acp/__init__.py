"""Antigravity (``agy acp``) behavior for the generic ACP executor.

Google's Antigravity CLI serves ACP on stdio. This package holds only what differs
from a protocol-only ACP agent; the composed :data:`ANTIGRAVITY_ACP_EXTENSION` is
injected by :mod:`omnigent.inner.antigravity_acp.harness`.

- Credentials come from the same Gemini setup as ``antigravity-native``: a Gemini
  API key or gateway, or a Databricks profile served through the local Unity
  Gateway proxy. Without one, agy uses its own Google sign-in (``agy acp --login``).
- The Omnigent system prompt goes in ``session/new`` ``_meta`` when agy advertises
  ``agentCapabilities._meta.antigravity.systemPrompt.append``.
- File writes are not delegated: offering them makes agy replace its diff edits
  with whole-file writes.
- agy ends a failed turn normally and writes the error as message text; that text
  becomes a turn error.
- A fresh agy session gets the earlier turns, tool calls included, as one budgeted
  Markdown handoff (see :mod:`omnigent.inner.acp_handoff`).
- agy's tool calls are read on the generic protocol identity once their argument keys
  are renamed, with agy's own name trusted only as an MCP tool's machine name.
"""

from __future__ import annotations

import dataclasses
import os
import re
import shlex
from collections.abc import Mapping

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inner.acp_executor import AcpAgentConfig
from omnigent.inner.acp_extension import AcpExtension, AcpPermissionStance
from omnigent.inner.acp_handoff import render_handoff

GOOGLE_SIGN_IN_METHOD = "oauth-personal"
API_KEY_METHOD = "gemini-api-key"
_EXECUTOR_ERROR_PREFIX = "⚠ agent executor error:"
# A status-coded failure, e.g. "⚠ NOT_FOUND (code 404): Requested entity was not found."
_STATUS_ERROR_PATTERN = re.compile(r"⚠ [A-Z][A-Z_]* \(code \d+\):")
# agentInfo.version, e.g. "1.5.30" (or "v1.5.30").
_VERSION_PATTERN = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")
_STEERING_RELEASE = (1, 5, 0)


def configure_antigravity_acp(config: AcpAgentConfig) -> AcpAgentConfig:
    """Resolve the Gemini credential and auth method for one ``agy acp`` process.

    :param config: The generic config built from the ``HARNESS_ACP_*`` env.
    :returns: The config with agy's environment, auth method and, for a
        Databricks profile, the command wrapped in the Unity Gateway proxy.
    :raises OmnigentError: When the configured Gemini provider is unusable.
    """
    from omnigent.harnesses.antigravity_native.credentials import resolve_antigravity_credentials
    from omnigent.harnesses.antigravity_native.gateway import wrap_agy_gateway_launch

    env = {**config.spawn_env, "AGY_CLI_DISABLE_AUTO_UPDATE": "true"}
    try:
        credentials = resolve_antigravity_credentials()
    except OmnigentError as exc:
        raise OmnigentError(
            exc.message + " Run omni setup on the host to repair the Gemini configuration.",
            code=ErrorCode.HARNESS_NOT_CONFIGURED,
        ) from None
    if credentials is None:
        return dataclasses.replace(config, spawn_env=env, auth_method_id=GOOGLE_SIGN_IN_METHOD)
    env.update(credentials.environment())
    config_file = os.environ.get("DATABRICKS_CONFIG_FILE")
    if credentials.profile is not None and config_file:
        # The gateway resolves the profile again and must read the same profile file.
        env["DATABRICKS_CONFIG_FILE"] = config_file
    argv = wrap_agy_gateway_launch(shlex.split(config.command), env)
    return dataclasses.replace(
        config,
        command=shlex.join(argv),
        spawn_env=env,
        auth_method_id=API_KEY_METHOD,
        model=config.model or credentials.model,
    )


def antigravity_system_prompt_meta(
    initialize_result: Mapping[str, object], system_prompt: str
) -> dict[str, object] | None:
    """Return the ``session/new`` ``_meta`` that appends *system_prompt*, if supported."""
    capabilities = initialize_result.get("agentCapabilities")
    meta = capabilities.get("_meta") if isinstance(capabilities, dict) else None
    vendor = meta.get("antigravity") if isinstance(meta, dict) else None
    prompt = vendor.get("systemPrompt") if isinstance(vendor, dict) else None
    if not isinstance(prompt, dict) or prompt.get("append") is not True:
        return None
    return {"antigravity": {"systemPrompt": {"append": system_prompt}}}


def antigravity_steers_with_prompt(initialize_result: Mapping[str, object]) -> bool:
    """Whether agy steers a running turn with the next prompt, from its reported version.

    agy 1.5.0 steers a running turn; 1.4 queues the prompt until the turn ends.
    """
    info = initialize_result.get("agentInfo")
    version = info.get("version") if isinstance(info, dict) else None
    match = _VERSION_PATTERN.match(version.strip()) if isinstance(version, str) else None
    if match is None:
        return False
    return tuple(int(part) for part in match.groups()) >= _STEERING_RELEASE


def antigravity_turn_error(text: str) -> str | None:
    """Return agy's error message when a message chunk reports a failed turn.

    agy writes failures as reply text in two shapes; a reply that merely
    contains ``⚠`` mid-text is an ordinary answer.
    """
    stripped = text.strip()
    if stripped.startswith(_EXECUTOR_ERROR_PREFIX) or _STATUS_ERROR_PATTERN.match(stripped):
        return stripped
    return None


# agy offers only ``default``, ``accept-edits`` and ``plan`` (``yolo`` and ``auto_edit``
# are refused), so Omnigent answers its requests itself and keeps agy in ``default``
# for the modes it has no session id for.
ANTIGRAVITY_PERMISSION_STANCE = AcpPermissionStance(
    session_modes={
        "auto": "default",
        "default": "default",
        "bypassPermissions": "default",
        "acceptEdits": "accept-edits",
        "plan": "plan",
    },
    auto_edit_modes=frozenset({"acceptEdits"}),
)

# agy's generic MCP tool, whose input names the server and tool it routes to.
_GENERIC_MCP_TOOL = "call_mcp_tool"
# agy's argument keys for a command and for a file or directory target, renamed onto the
# keys the generic identity reads.
_AGY_ARGUMENT_KEYS = {
    "CommandLine": "command",
    "AbsolutePath": "path",
    "TargetFile": "path",
    "DirectoryPath": "path",
    "SearchPath": "path",
    "SearchDirectory": "path",
}


def _routed_mcp_call(
    adapted: dict[str, object], raw: object
) -> tuple[dict[str, object], str | None]:
    """agy's generic ``call_mcp_tool``, named ``mcp_<server>_<tool>`` with the tool's own input.

    agy routes the call by ``ServerName`` and ``ToolName`` and passes ``Arguments`` to the
    tool, so the call resolves exactly like agy's own ``mcp_<server>_<tool>`` name. A routing
    it can't read gets an empty kind, which the identity refuses.
    """
    if raw is None or raw == {}:
        # Not routed yet: claim no kind or tool, so a routed request or update can still
        # name it, and a bare request with no routing anywhere stays unidentified.
        adapted.pop("kind", None)
        return adapted, None
    server = raw.get("ServerName") if isinstance(raw, dict) else None
    tool = raw.get("ToolName") if isinstance(raw, dict) else None
    arguments = raw.get("Arguments", {}) if isinstance(raw, dict) else None
    if not (isinstance(server, str) and server and isinstance(tool, str) and tool) or not (
        isinstance(arguments, dict)
    ):
        return {**adapted, "kind": ""}, None
    return {**adapted, "rawInput": dict(arguments)}, f"mcp_{server}_{tool}"


def antigravity_tool_call(tool_call: Mapping[str, object]) -> tuple[dict[str, object], str | None]:
    """Put an agy tool call on the generic identity's keys, with agy's MCP tool name.

    The identity still comes from ACP's kind. Two keys for one target leave it unreadable,
    so the call fails closed. A search is a read of the path it names.
    agy's own ``name`` is offered as the machine name only for an MCP call: its
    ``mcp_<server>_<tool>`` name, or the server and tool its ``call_mcp_tool`` routes to.
    """
    adapted = dict(tool_call)
    raw = tool_call.get("rawInput")
    name = tool_call.get("name")
    if name == _GENERIC_MCP_TOOL:
        return _routed_mcp_call(adapted, raw)
    if isinstance(raw, dict):
        args = dict(raw)
        for agy_key, key in _AGY_ARGUMENT_KEYS.items():
            if agy_key in args:
                value = args.pop(agy_key)
                # A second value for the same target is ambiguous; ``None`` makes it unreadable.
                args[key] = None if key in args else value
        adapted["rawInput"] = args
    if adapted.get("kind") == "search":
        adapted["kind"] = "read"
    mcp_name = isinstance(name, str) and name.startswith("mcp_")
    return adapted, name if mcp_name else None


ANTIGRAVITY_ACP_EXTENSION = AcpExtension(
    name="antigravity",
    configure=configure_antigravity_acp,
    system_prompt_meta=antigravity_system_prompt_meta,
    delegate_fs_writes=False,
    turn_error_text=antigravity_turn_error,
    # agy rejects unknown model ids; answering on its default would mislabel the turn.
    strict_model_selection=True,
    steers_with_prompt=antigravity_steers_with_prompt,
    permission_stance=ANTIGRAVITY_PERMISSION_STANCE,
    history_handoff=render_handoff,
    tool_call_adapter=antigravity_tool_call,
)

__all__ = ["ANTIGRAVITY_ACP_EXTENSION"]

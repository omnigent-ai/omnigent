"""DeepSeek Harness executor driving ``dsh --profile sdk`` over stdio JSON-RPC.

``@deepseek-ai/dsh`` ships a first-party SDK profile: a newline-delimited
JSON-RPC 2.0 server on stdio (``serverInfo.name == "deepseek-harness-sdk-runtime"``)
that DeepSeek's own Python and TypeScript SDKs drive. This executor speaks that
protocol directly, so the integration depends on the official CLI alone.

Why this profile and not ``dsh --profile acp``: the ACP profile exists
(``agentInfo.name == "deepseek-harness-acp"``, protocol version 1), but it
reports ``promptCapabilities.image: false``, advertises MCP over HTTP only, and
Omnigent's generic ACP CLI rows own their auth and model selection, so a
``/model`` pick and ``inference:`` gateway bindings are rejected up front and a
session can only be rebuilt cold. The SDK profile carries all of those: a
session overlay routes the model, native images ride as encoded blocks, and
``session/resume`` reattaches a stored session.

Three model and authentication routes, selected by what the spawn environment
carries:

1. **Gateway route** — an Omnigent gateway, a provider binding from
   ``inference.harnesses``, or a plain OpenAI-compatible endpoint (vLLM
   included). The session overlay mounts ``@deepseek-ai/dsh-llm-pi-ai/provider``
   for the route and attaches ``compaction-basic`` to it, and ``initialize``
   names that provider.
2. **DeepSeek API key** — ``DEEPSEEK_API_KEY`` in the spawn environment, with
   ``initialize`` naming the built-in ``deepseek-official`` provider.
3. **Stored ``dsh`` login** — neither of the above; ``dsh`` reads its own
   credentials from ``DSH_HOME``.

Environment read by this module:

``OMNIGENT_DSH_PATH``
    Absolute path to the ``dsh`` binary, else it is resolved off ``PATH`` and
    the usual global npm locations.
``DEEPSEEK_API_KEY``
    Route 2 above.
``DEEPSEEK_BASE_URL``
    An OpenAI-compatible API root, enabling route 1 without a binding.
``DSH_HOME``
    Honoured as ``dsh``'s own profile home; a session copy is used so the
    user's ``profiles/sdk`` tree is never mutated.
``OMNIGENT_ACP_MCP``
    Shared kill switch for bridging Omnigent's own tools over MCP.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import pathlib
import shutil
import tempfile
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Protocol, TypeAlias, cast

import yaml

from omnigent._platform import resolve_cli_binary
from omnigent.inner._acp_omnigent_mcp import OmnigentAcpMcp
from omnigent.inner._subprocess_lifecycle import close_subprocess_transport, terminate_subprocess
from omnigent.inner.agent_env import clean_agent_env, declared_passthrough
from omnigent.inner.datamodel import OSEnvSpec
from omnigent.inner.executor import (
    CompactionComplete,
    CompactionStarted,
    Executor,
    ExecutorConfig,
    ExecutorError,
    ExecutorEvent,
    Message,
    ReasoningChunk,
    SubAgentCompleted,
    SubAgentStarted,
    TextChunk,
    ToolCallComplete,
    ToolCallRequest,
    ToolCallStatus,
    ToolSpec,
    TurnComplete,
    describe_exception,
    pending_interruption_marker,
)
from omnigent.inner.native_attachments import (
    FRAMEWORK_NOTICE_BLOCK_TYPE,
    framework_notices,
    parse_data_uri,
)
from omnigent.inner.sandbox import reject_unsupported_harness_sandbox
from omnigent.llms._usage_observer import notify_from_dict as _notify_usage_from_dict
from omnigent.models.model_fallbacks import DEEPSEEK_SDK_DEFAULT_MODEL
from omnigent.util.reasoning_effort import EFFORT_CLEAR_VALUES, validate_effort

logger = logging.getLogger(__name__)

_JsonObject: TypeAlias = dict[str, Any]  # type: ignore[explicit-any]

#: Binary-path override, read through ``resolve_harness_path("deepseek")``.
_DSH_PATH_ENV = "OMNIGENT_DSH_PATH"
#: The provider id ``dsh`` ships for DeepSeek's own API.
_OFFICIAL_PROVIDER = "deepseek-official"
#: Default model of the shipped ``agent-default-model`` row.
_OFFICIAL_MODEL = DEEPSEEK_SDK_DEFAULT_MODEL
#: Route id this executor mounts for an OpenAI-compatible gateway.
_GATEWAY_PROVIDER = "omnigent-gateway"
#: Environment variable the mounted route reads its key from.
_GATEWAY_KEY_ENV = "OMNIGENT_DSH_GATEWAY_KEY"

_PROVIDER_ROW_PLUGIN = "@deepseek-ai/dsh-llm-pi-ai/provider"
_MCP_SERVER_ROW_PLUGIN = "@deepseek-ai/dsh-mcp-manager/server"
_MCP_SERVER_NAME = "omnigent"

_STREAM_READ_CHUNK_SIZE = 65536
#: Idle budget per turn; a dead ``dsh`` delivers EOF and the harness watchdog
#: bounds the rest.
_TURN_IDLE_TIMEOUT_S = 120.0
_HANDSHAKE_TIMEOUT_S = 60.0
#: ``close_session`` spends this on ``shutdown`` and again on SIGTERM; both must
#: fit the adapter's 3 s interrupt slice so SIGKILL is still sent inside it.
_RPC_CLOSE_REAP_TIMEOUT_S = 1.0
_RPC_CLOSE_KILL_TIMEOUT_S = 1.0
_STDERR_LINE_LIMIT = 50

#: Compaction policy attached to a mounted route. The plugin default
#: ``headroomTokens`` of 65536 silently disables compaction on windows under
#: ~80k, so the headroom follows the window instead.
_COMPACTION_THRESHOLD_RATIO = 0.78
_COMPACTION_MAX_HEADROOM_TOKENS = 16384

_DEFAULT_CONTEXT_WINDOW = 131072
_DEFAULT_MAX_TOKENS = 32768
_DEFAULT_CONFIG_OUTPUT_LIMIT = ExecutorConfig.max_tokens

#: ``deepseek-official`` accepts off | low | high | max. Omnigent's OpenAI
#: vocabulary is wider, so rungs resolve downward on the official route: asking
#: for medium spends fewer tokens than asked for rather than more.
_DSH_EFFORTS: Mapping[str, str] = {
    "none": "off",
    "minimal": "low",
    "low": "low",
    "medium": "low",
    "high": "high",
    "xhigh": "max",
}
#: Mounted ``llm-pi-ai`` gateway routes accept the full OpenAI thinking ladder.
_DSH_GATEWAY_EFFORTS: Mapping[str, str] = {
    "none": "off",
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
}
#: Wire spellings declared on a mounted gateway model when an effort is set.
_GATEWAY_REASONING_EFFORTS: Mapping[str, str] = {
    "off": "none",
    "minimal": "minimal",
    "low": "low",
    "medium": "medium",
    "high": "high",
    "xhigh": "xhigh",
    "max": "xhigh",
}
#: Omnigent effort vocabulary this harness advertises (``EffortFamily.OPENAI``).
_DEEPSEEK_EFFORTS = frozenset(_DSH_EFFORTS)

_DSH_ENV_ALLOW_PREFIXES = (
    "DSH_",
    "DEEPSEEK_",
    "HTTP_",
    "HTTPS_",
    "ALL_PROXY",
    "NO_PROXY",
    "SSL_",
    "NODE_",
    "XDG_",
    "LANG",
    "LC_",
)
_DSH_ENV_ALLOW_EXACT = (
    "HOME",
    "PATH",
    "TERM",
    "TMPDIR",
    "TMP",
    "TEMP",
    "USER",
    "LOGNAME",
    "SHELL",
    "TZ",
)

#: Approval outcomes the SDK server accepts; anything else fails closed.
_APPROVAL_ALLOW = "allowed-once"
_APPROVAL_REJECT = "rejected"
_APPROVAL_CANCEL = "cancelled"


class _ToolExecutor(Protocol):
    """Tool bridge the adapter installs, carrying the harness-owned call id."""

    def __call__(
        self,
        name: str,
        args: _JsonObject,
        /,
        *,
        call_id: str | None = None,
    ) -> Awaitable[_JsonObject] | _JsonObject: ...


_ElicitationHandler: TypeAlias = Callable[[str, _JsonObject], Awaitable[bool]]
_AskQuestionHandler: TypeAlias = Callable[[_JsonObject], Awaitable[Any]]  # type: ignore[explicit-any]


def _find_dsh_cli() -> str | None:
    """Resolve the ``dsh`` CLI (override, then ``PATH``, then global installs)."""
    return resolve_cli_binary("dsh", env_var=_DSH_PATH_ENV)


def _clean_dsh_env(extra_allowed: Sequence[str] = ()) -> dict[str, str]:
    """The complete child environment: base names plus this harness's families.

    Credential families Omnigent does not route here (``AWS_*``,
    ``DATABRICKS_*``, other providers' keys) deliberately do not match; a spec
    opts in through ``os_env.sandbox.env_passthrough``.
    """
    return clean_agent_env(
        allow_prefixes=_DSH_ENV_ALLOW_PREFIXES,
        allow_exact=_DSH_ENV_ALLOW_EXACT,
        extra_allowed=tuple(extra_allowed),
    )


def _effort_for_dsh(raw: object, *, gateway: bool = False) -> str | None:
    """Map an Omnigent reasoning effort onto a ``dsh`` effort id.

    :param raw: The requested effort, or ``None``/a clear value for "leave it".
    :param gateway: Whether the session routes through a mounted ``llm-pi-ai``
        gateway, which preserves all OpenAI effort rungs instead of clamping to
        ``deepseek-official``'s four levels.
    :returns: A ``dsh`` effort id, or ``None`` to omit the field.
    :raises ValueError: When the value is outside this harness's vocabulary.
    """
    if raw is None:
        return None
    text = str(raw).strip().lower()
    if not text or text in EFFORT_CLEAR_VALUES:
        return None
    effort = validate_effort(text, "deepseek", _DEEPSEEK_EFFORTS)
    table = _DSH_GATEWAY_EFFORTS if gateway else _DSH_EFFORTS
    return table.get(str(effort))


@dataclass(frozen=True)
class DeepSeekRoute:
    """How a session reaches its model.

    :param provider: Provider id named in ``initialize``.
    :param model: Model id named in ``initialize``.
    :param base_url: OpenAI-compatible API root for a mounted route, else
        ``None`` for DeepSeek's own provider.
    :param api_key: Key for a mounted route, passed through the environment.
    :param wire_api: ``"openai-completions"`` or ``"openai-responses"``.
    :param context_window: Route context window, used for compaction headroom.
    :param max_tokens: Route output cap.
    :param explicit_output_limit: Caller-pinned per-turn output cap, if any.
    """

    provider: str = _OFFICIAL_PROVIDER
    model: str = _OFFICIAL_MODEL
    base_url: str | None = None
    api_key: str | None = None
    wire_api: str = "openai-completions"
    context_window: int = _DEFAULT_CONTEXT_WINDOW
    max_tokens: int = _DEFAULT_MAX_TOKENS
    explicit_output_limit: int | None = None

    @property
    def mounts_provider(self) -> bool:
        """Whether this route needs a provider row in the session overlay."""
        return self.base_url is not None

    def with_model(self, model: str | None) -> DeepSeekRoute:
        """This route with *model* applied when the caller pinned one."""
        if not model or model == self.model:
            return self
        return replace(self, model=model)


def resolve_route(
    *,
    model: str | None,
    base_url: str | None,
    api_key: str | None,
    wire_api: str | None = None,
    context_window: int | None = None,
    max_tokens: int | None = None,
) -> DeepSeekRoute:
    """Pick the model route from what the spawn environment carries."""
    explicit_context = context_window if context_window and context_window > 0 else None
    explicit_limit = max_tokens if max_tokens and max_tokens > 0 else None
    if base_url:
        return DeepSeekRoute(
            provider=_GATEWAY_PROVIDER,
            model=(model or "").strip(),
            base_url=base_url,
            api_key=api_key,
            wire_api=wire_api or "openai-completions",
            context_window=explicit_context or _DEFAULT_CONTEXT_WINDOW,
            max_tokens=explicit_limit or _DEFAULT_MAX_TOKENS,
            explicit_output_limit=explicit_limit,
        )
    return DeepSeekRoute(
        provider=_OFFICIAL_PROVIDER,
        model=model or _OFFICIAL_MODEL,
        context_window=explicit_context or _DEFAULT_CONTEXT_WINDOW,
        max_tokens=explicit_limit or _DEFAULT_MAX_TOKENS,
        explicit_output_limit=explicit_limit,
    )


def _resolve_turn_max_tokens(config: ExecutorConfig | None, route: DeepSeekRoute) -> int | None:
    """Resolve per-turn ``initialize.maxTokens`` with explicit precedence.

    Precedence: explicit non-default ``config.max_tokens`` ->
    ``config.extra["max_tokens"]`` (set by :class:`ExecutorAdapter` from
    ``request.max_output_tokens``) -> ``route.explicit_output_limit`` (from
    ``HARNESS_DEEPSEEK_MAX_TOKENS`` or provider ``max_output_tokens``) ->
    ``None`` (defer to the route/catalog cap).
    """
    raw: object = None
    if config is not None:
        if config.max_tokens is not None and config.max_tokens != _DEFAULT_CONFIG_OUTPUT_LIMIT:
            raw = config.max_tokens
        elif config.extra and config.extra.get("max_tokens") is not None:
            raw = config.extra.get("max_tokens")
    if raw is None:
        return route.explicit_output_limit
    if isinstance(raw, bool):
        raise ValueError(f"max_tokens must be a positive integer, got {raw!r}")
    try:
        limit = int(cast(Any, raw))  # type: ignore[explicit-any]
    except (TypeError, ValueError) as exc:
        raise ValueError(f"max_tokens must be a positive integer, got {raw!r}") from exc
    if limit <= 0:
        raise ValueError(f"max_tokens must be a positive integer, got {raw!r}")
    return limit


def _compaction_headroom(context_window: int) -> int:
    """Headroom that keeps compaction live on small windows."""
    return max(1024, min(_COMPACTION_MAX_HEADROOM_TOKENS, context_window // 5))


def build_session_overlay(
    *,
    route: DeepSeekRoute,
    instructions: str | None,
    mcp_servers: Sequence[_JsonObject] = (),
    disable_tool_plugins: bool = True,
    reasoning: bool = False,
    max_tokens_override: int | None = None,
) -> list[_JsonObject]:
    """Build the ``--patch`` overlay entries for one session.

    Each list item is a separate patch: an ``insert`` item carries no sibling
    override keys, because the overlay loader applies the insert and returns
    before reading them.

    :param route: The model route; a gateway route adds a provider row and its
        compaction policy.
    :param instructions: Agent instructions injected as the persona prefix, so
        no file is written into the user's workspace.
    :param mcp_servers: ``mcp-manager`` server rows, already in row form.
    :param disable_tool_plugins: Whether to revert the SDK profile's opt-in to
        the plugin tool manager and Desktop-only action-card recommendation
        skills.
    :param reasoning: Whether an explicit reasoning effort was requested, so a
        mounted gateway model declares ``reasoningEfforts`` for ``initialize``.
    :param max_tokens_override: Per-turn ``maxTokens`` cap, lifting the mounted
        gateway model ceiling when larger than ``route.max_tokens``.
    """
    entries: list[_JsonObject] = []
    inserts: list[_JsonObject] = []

    if route.mounts_provider:
        if not route.model.strip():
            raise ValueError(
                "DeepSeek gateway route requires an explicit model ID (set executor.model, "
                "provider openai.models.default, or HARNESS_DEEPSEEK_MODEL)."
            )
        route_max_tokens = (
            max(route.max_tokens, max_tokens_override)
            if max_tokens_override is not None
            else route.max_tokens
        )
        model_entry: _JsonObject = {
            "id": route.model,
            "contextWindow": route.context_window,
            "maxTokens": route_max_tokens,
            "input": ["text", "image"],
        }
        if reasoning:
            model_entry["reasoningEfforts"] = dict(_GATEWAY_REASONING_EFFORTS)
        inserts.append(
            {
                "id": f"llm-pi-ai-{_GATEWAY_PROVIDER}",
                "name": _PROVIDER_ROW_PLUGIN,
                "config": {
                    "provider": route.provider,
                    "displayName": "Omnigent gateway",
                    "apiKeyEnv": _GATEWAY_KEY_ENV,
                    "api": route.wire_api,
                    "baseURL": route.base_url,
                    "defaultContextWindow": route.context_window,
                    "defaultMaxTokens": route_max_tokens,
                    "models": [model_entry],
                },
            }
        )
    inserts.extend(dict(server) for server in mcp_servers)
    if inserts:
        entries.append({"insert": inserts})

    entries.append(
        {
            "id": "agent-default-model",
            "config": {"provider": route.provider, "model": route.model},
        }
    )
    if route.mounts_provider:
        entries.append(
            {
                "id": "compaction-basic",
                "config": {
                    "thresholdRatio": _COMPACTION_THRESHOLD_RATIO,
                    "headroomTokens": _compaction_headroom(route.context_window),
                    "modelPolicies": [
                        {
                            "provider": route.provider,
                            "model": route.model,
                            "thresholdRatio": _COMPACTION_THRESHOLD_RATIO,
                            "headroomTokens": _compaction_headroom(route.context_window),
                        }
                    ],
                },
            }
        )
    if instructions:
        # Interpolation of ``{{name}}`` groups is strict, so the composed
        # instructions go in verbatim with braces left alone by us.
        entries.append(
            {
                "id": "system-prompt",
                "config": {
                    "includeHarnessIdentity": True,
                    "includeRuntimeContext": True,
                    "personaSuffix": instructions,
                },
            }
        )
    if disable_tool_plugins:
        entries.append({"id": "tool-plugin-manager", "disabled": True})
        entries.append({"id": "action-cards", "config": {"enabled": False}})
    return entries


def mcp_server_rows(acp_servers: Sequence[_JsonObject]) -> list[_JsonObject]:
    """Convert Omnigent's ACP-shaped MCP server list into overlay rows.

    ``mcp-manager`` takes ``env`` as a dict and refuses ``enabled`` on a row,
    so a row is switched off by omitting it rather than by a flag.
    """
    rows: list[_JsonObject] = []
    for server in acp_servers:
        name = str(server.get("name") or _MCP_SERVER_NAME)
        command = server.get("command")
        if not isinstance(command, str) or not command:
            continue
        env_pairs = server.get("env")
        env: dict[str, str] = {}
        if isinstance(env_pairs, list):
            for pair in env_pairs:
                if isinstance(pair, dict) and isinstance(pair.get("name"), str):
                    env[str(pair["name"])] = str(pair.get("value", ""))
        args = [str(arg) for arg in server.get("args", []) if isinstance(arg, str)]
        rows.append(
            {
                "id": f"mcp-server-{name}",
                "name": _MCP_SERVER_ROW_PLUGIN,
                "config": {
                    "serverName": name,
                    "transport": "stdio",
                    "command": command,
                    "args": args,
                    "env": env,
                },
            }
        )
    return rows


def _write_overlay(tmp_dir: str, entries: Sequence[_JsonObject]) -> str:
    """Write the overlay YAML and return its absolute path."""
    path = os.path.join(tmp_dir, "omnigent-session.patch.yml")
    with open(path, "w", encoding="utf-8") as handle:
        yaml.safe_dump(list(entries), handle, allow_unicode=True, sort_keys=False)
    return path


def _usage_from_dsh(usage: object) -> dict[str, int] | None:
    """Translate a ``dsh`` ``TokenUsage`` into Omnigent usage keys.

    The harness reports disjoint counts, so billed input is the sum of the
    prompt and both cache sides.
    """
    if not isinstance(usage, Mapping):
        return None
    read = int(usage.get("cacheReadTokens") or 0)
    write = int(usage.get("cacheWriteTokens") or 0)
    prompt = int(usage.get("inputTokens") or 0)
    output = int(usage.get("outputTokens") or 0)
    total = prompt + read + write + output
    if total == 0:
        return None
    return {
        "input_tokens": prompt + read + write,
        "output_tokens": output,
        "total_tokens": total,
        "cache_read_input_tokens": read,
        "cache_creation_input_tokens": write,
    }


def _as_int(value: object) -> int:
    """A JSON number from the harness as an int, zero when it is not one."""
    return int(value) if isinstance(value, (int, float)) and not isinstance(value, bool) else 0


def _accumulate_usage(entries: Sequence[Mapping[str, int]]) -> dict[str, int] | None:
    """Sum per-step usage so a multi-step turn bills for every model call."""
    if not entries:
        return None
    totals: dict[str, int] = {}
    for entry in entries:
        for key, value in entry.items():
            totals[key] = totals.get(key, 0) + int(value)
    return totals


#: Raster types the SDK server admits on an encoded image block.
_IMAGE_MIME_TYPES = frozenset({"image/png", "image/jpeg", "image/webp", "image/gif"})


def _split_prompt_content(content: str | Sequence[_JsonObject]) -> list[_JsonObject]:
    """Build ``contentBlocks`` for ``session/prompt`` from Omnigent content.

    Text blocks join into one text block; an inline ``data:`` image becomes an
    encoded image block. JSON-encoding blocks into the text would make the
    model read a data URI as prose, so an unsupported block fails the turn
    loudly instead.

    :raises ValueError: On a non-``data:`` image URI or an unknown block type.
    """
    if isinstance(content, str):
        text = content.strip()
        return [{"type": "text", "text": content}] if text else []

    texts: list[str] = []
    images: list[_JsonObject] = []
    for block in content:
        if not isinstance(block, dict):
            raise ValueError(f"unsupported prompt block: {block!r}")
        kind = block.get("type")
        if kind == FRAMEWORK_NOTICE_BLOCK_TYPE:
            texts.extend(framework_notices([block]))
            continue
        if kind in {"text", "input_text", "output_text"}:
            value = block.get("text")
            if isinstance(value, str) and value:
                texts.append(value)
            continue
        if kind == "input_image":
            uri = block.get("image_url") or block.get("url") or block.get("data")
            if not isinstance(uri, str) or not uri.startswith("data:"):
                raise ValueError(
                    "dsh accepts inline image bytes only; an external image URL "
                    "cannot be fetched by the harness"
                )
            parsed = parse_data_uri(uri)
            mime = parsed.mime_type if parsed.mime_type in _IMAGE_MIME_TYPES else "image/png"
            images.append({"type": "image", "data": parsed.base64_payload, "mimeType": mime})
            continue
        if kind == "input_file":
            name = block.get("filename") or "attachment"
            payload = block.get("file_data")
            if isinstance(payload, str) and payload.startswith("data:"):
                parsed = parse_data_uri(payload)
                if parsed.mime_type.startswith("text/"):
                    decoded = base64.b64decode(parsed.base64_payload).decode(
                        "utf-8", errors="replace"
                    )
                    texts.append(f"Attached file {name}:\n{decoded}")
                    continue
            logger.warning("DeepSeekExecutor: skipping binary attachment %s", name)
            continue
        raise ValueError(f"unsupported prompt block type: {kind!r}")

    blocks: list[_JsonObject] = []
    joined = "\n\n".join(texts).strip()
    if joined:
        blocks.append({"type": "text", "text": joined})
    blocks.extend(images)
    return blocks


def _latest_user_content(messages: Sequence[Message]) -> str | list[_JsonObject]:
    """The newest user content, keeping block lists for multimodal input."""
    for message in reversed(messages):
        if message.get("role") != "user":
            continue
        content = message.get("content")
        if content is None:
            return ""
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return list(content)
        return str(content)
    return ""


def _render_history(messages: Sequence[Message]) -> str:
    """Flatten prior turns for a cold rebuild, as pi and codex do."""
    lines: list[str] = []
    for message in messages[:-1]:
        role = str(message.get("role") or "user")
        content = message.get("content")
        if isinstance(content, list):
            text = "\n".join(
                str(block.get("text", ""))
                for block in content
                if isinstance(block, dict) and block.get("text")
            )
        else:
            text = "" if content is None else str(content)
        if text.strip():
            lines.append(f"{role}: {text}")
    return "\n".join(lines)


def build_prompt(
    messages: Sequence[Message],
    *,
    is_first_turn: bool,
    after_interrupt: bool = False,
) -> str | list[_JsonObject]:
    """The prompt for this turn.

    A resumed or continuing session receives only the newest user content; a
    fresh subprocess with prior history receives the transcript ahead of it.
    """
    latest = _latest_user_content(messages)
    marker = pending_interruption_marker(list(messages)) if after_interrupt else None
    if is_first_turn and len(messages) > 1:
        history = _render_history(messages)
        if history:
            prefix = (
                f"Conversation so far:\n{history}\n\n"
                "Respond to the latest user message, using the conversation above as context."
            )
            if isinstance(latest, list):
                return [{"type": "input_text", "text": prefix}, *latest]
            latest = f"{prefix}\n\n{latest}"
    if marker is None:
        return latest
    if isinstance(latest, list):
        return [{"type": "input_text", "text": marker}, *latest]
    return f"{marker}\n\n{latest}"


class _Process(Protocol):
    """The subprocess surface this module uses, so fakes type-check."""

    stdin: asyncio.StreamWriter | None
    stdout: asyncio.StreamReader | None
    stderr: asyncio.StreamReader | None
    returncode: int | None
    pid: int

    def terminate(self) -> None: ...
    def kill(self) -> None: ...
    async def wait(self) -> int: ...


async def _create_subprocess_exec(
    program: str,
    *args: str,
    stdin: int | None = None,
    stdout: int | None = None,
    stderr: int | None = None,
    env: Mapping[str, str] | None = None,
    cwd: str | None = None,
) -> Any:  # type: ignore[explicit-any]
    """Start ``dsh`` through this module's test seam.

    Module-local so tests can stub subprocess creation without patching
    ``asyncio.create_subprocess_exec`` globally, which would leak the stub into
    every other test in the process.
    """
    return await asyncio.create_subprocess_exec(
        program,
        *args,
        stdin=stdin,
        stdout=stdout,
        stderr=stderr,
        env=dict(env) if env is not None else None,
        cwd=cwd,
    )


class HarnessTransportClosed(RuntimeError):
    """``dsh`` closed its stdout before answering.

    :param replay_safe: Whether the prompt is known not to have reached the
        model, so the turn can be retried without duplicating work.
    """

    def __init__(self, detail: str, *, replay_safe: bool = False) -> None:
        super().__init__(detail)
        self.replay_safe = replay_safe


@dataclass
class _DeepSeekRpcSession:
    """One ``dsh --profile sdk`` subprocess and its JSON-RPC conversation."""

    approval_handler: Callable[[_JsonObject], Awaitable[str]] | None = None
    question_handler: Callable[[_JsonObject], Awaitable[_JsonObject]] | None = None
    event_observer: Callable[[_JsonObject], None] | None = None
    process: Any = None  # type: ignore[explicit-any]
    _events: asyncio.Queue[tuple[int, _JsonObject] | None] = field(default_factory=asyncio.Queue)
    _pending: dict[str, asyncio.Future[tuple[int, _JsonObject]]] = field(default_factory=dict)
    _stdin_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    _read_task: asyncio.Task[None] | None = None
    _stderr_task: asyncio.Task[None] | None = None
    _stderr_lines: list[str] = field(default_factory=list)
    _transport_error: HarnessTransportClosed | None = None
    _request_tasks: set[asyncio.Task[None]] = field(default_factory=set)
    _answered_questions: set[str] = field(default_factory=set)
    _tmp_dir: str | None = None
    _progress_seen: bool = False
    _prompt_transmitted: bool = False
    _rx_seq: int = 0
    last_prompt_ack_seq: int = 0

    def mark_turn_start(self) -> None:
        """Reset per-turn delivery markers before sending a new prompt."""
        self._progress_seen = False
        self._prompt_transmitted = False

    async def start(
        self,
        *,
        dsh_path: str,
        overlay_path: str,
        env: Mapping[str, str],
        cwd: str | None,
        tmp_dir: str | None = None,
    ) -> None:
        """Spawn ``dsh --profile sdk`` with the session overlay."""
        self._tmp_dir = tmp_dir
        args = [dsh_path, "--profile", "sdk", "--patch", overlay_path]
        logger.debug("DeepSeekExecutor: spawning %s", " ".join(args))
        self.process = await _create_subprocess_exec(
            *args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
            cwd=cwd,
        )
        self._read_task = asyncio.create_task(self._reader())
        self._stderr_task = asyncio.create_task(self._stderr_reader())

    # ── wire ────────────────────────────────────────────────────────────────
    async def request_with_seq(
        self, method: str, params: _JsonObject | None = None
    ) -> tuple[int, _JsonObject]:
        """Send a request and await its correlated response and wire sequence."""
        is_prompt = method == "session/prompt"
        if self._transport_error is not None:
            raise HarnessTransportClosed(
                str(self._transport_error),
                replay_safe=not self._prompt_transmitted,
            )
        request_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        future: asyncio.Future[tuple[int, _JsonObject]] = loop.create_future()
        self._pending[request_id] = future
        payload: _JsonObject = {"jsonrpc": "2.0", "id": request_id, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            await self._send(payload, marks_prompt=is_prompt)
            ack_seq, response = await future
        finally:
            self._pending.pop(request_id, None)
            if not future.done():
                future.cancel()
            elif not future.cancelled():
                future.exception()
        error = response.get("error")
        if error:
            raise RuntimeError(f"dsh {method} failed: {error}")
        result = response.get("result")
        return ack_seq, result if isinstance(result, dict) else {}

    async def request(self, method: str, params: _JsonObject | None = None) -> _JsonObject:
        """Send a request and await its correlated response."""
        _, result = await self.request_with_seq(method, params)
        return result

    async def _send(self, payload: _JsonObject, *, marks_prompt: bool = False) -> None:
        process = self.process
        stdin = None if process is None else process.stdin
        is_closing = getattr(stdin, "is_closing", None)
        if stdin is None or (callable(is_closing) and bool(is_closing())):
            raise HarnessTransportClosed(
                "dsh stdin is not available",
                replay_safe=not self._prompt_transmitted,
            )
        encoded = (json.dumps(payload) + "\n").encode("utf-8")
        async with self._stdin_lock:
            try:
                process.stdin.write(encoded)
            except OSError as exc:
                raise HarnessTransportClosed(
                    f"dsh stdin write failed: {describe_exception(exc)}",
                    replay_safe=not self._prompt_transmitted,
                ) from exc
            if marks_prompt:
                # Once prompt bytes enter the pipe buffer, the child may read
                # them before closing; delivery can no longer be proven absent.
                self._prompt_transmitted = True
            await process.stdin.drain()

    async def _respond(self, request_id: object, result: _JsonObject) -> None:
        with contextlib.suppress(Exception):
            await self._send({"jsonrpc": "2.0", "id": request_id, "result": result})

    async def _respond_error(self, request_id: object, code: int, message: str) -> None:
        with contextlib.suppress(Exception):
            await self._send(
                {
                    "jsonrpc": "2.0",
                    "id": request_id,
                    "error": {"code": code, "message": message},
                }
            )

    @staticmethod
    async def _iter_stream_chunks(stream: asyncio.StreamReader) -> AsyncIterator[bytes]:
        while True:
            chunk = await stream.read(_STREAM_READ_CHUNK_SIZE)
            if not chunk:
                break
            yield chunk

    @classmethod
    async def _iter_stream_lines(cls, stream: asyncio.StreamReader) -> AsyncIterator[bytes]:
        """Reassemble newline-delimited frames of any length.

        ``StreamReader.readline`` raises past its 64 KiB limit, and one session
        event can carry a whole assistant message.
        """
        buffer = bytearray()
        async for chunk in cls._iter_stream_chunks(stream):
            buffer.extend(chunk)
            while True:
                newline_index = buffer.find(b"\n")
                if newline_index < 0:
                    break
                line = bytes(buffer[: newline_index + 1])
                del buffer[: newline_index + 1]
                yield line
        if buffer:
            yield bytes(buffer)

    async def _reader(self) -> None:
        process = self.process
        if process is None or process.stdout is None:
            return
        try:
            async for raw_line in self._iter_stream_lines(process.stdout):
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    message = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug("DeepSeekExecutor: dropping malformed frame")
                    continue
                if not isinstance(message, dict):
                    continue
                self._rx_seq += 1
                rx_seq = self._rx_seq
                if "id" in message and "method" not in message:
                    self._progress_seen = True
                    future = self._pending.pop(str(message["id"]), None)
                    if future is not None and not future.done():
                        future.set_result((rx_seq, message))
                    continue
                if "id" in message and "method" in message:
                    task = asyncio.create_task(self._handle_server_request(message))
                    self._request_tasks.add(task)
                    task.add_done_callback(self._request_tasks.discard)
                    continue
                self._progress_seen = True
                if self.event_observer is not None:
                    try:
                        self.event_observer(message)
                    except Exception as exc:  # noqa: BLE001 — observer must not drop transport
                        logger.debug("DeepSeekExecutor: event observer failed: %s", exc)
                await self._events.put((rx_seq, message))
        except asyncio.CancelledError:
            self._note_closed("dsh transport cancelled")
            raise
        except Exception as exc:  # noqa: BLE001 — reader failures become transport errors
            self._note_closed(f"dsh transport failed: {describe_exception(exc)}")
            return
        self._note_closed("dsh closed stdout", clean_eof=True)

    def _note_closed(self, detail: str, *, clean_eof: bool = False) -> None:
        """Fail pending requests and wake the event consumer on EOF."""
        if self._transport_error is not None:
            return
        stderr = " ".join(self._stderr_lines[-5:]).strip()
        message = f"{detail}. Stderr: {stderr}" if stderr else detail
        error = HarnessTransportClosed(
            message,
            replay_safe=clean_eof and not self._progress_seen and not self._prompt_transmitted,
        )
        self._transport_error = error
        for future in list(self._pending.values()):
            if not future.done():
                future.set_exception(error)
        self._pending.clear()
        self._events.put_nowait(None)

    async def _stderr_reader(self) -> None:
        process = self.process
        if process is None or process.stderr is None:
            return
        with contextlib.suppress(asyncio.CancelledError, Exception):
            async for raw_line in self._iter_stream_lines(process.stderr):
                text = raw_line.decode("utf-8", errors="replace").rstrip()
                if not text:
                    continue
                self._stderr_lines.append(text)
                del self._stderr_lines[:-_STDERR_LINE_LIMIT]
                logger.debug("dsh stderr: %s", text)

    async def _handle_server_request(self, message: _JsonObject) -> None:
        """Answer an inbound ``approval/request`` or ``user-question/ask``."""
        method = str(message.get("method") or "")
        request_id = message.get("id")
        params = message.get("params")
        params = params if isinstance(params, dict) else {}
        try:
            if method == "approval/request":
                handler = self.approval_handler
                outcome = await handler(params) if handler is not None else _APPROVAL_REJECT
                await self._respond(request_id, {"outcome": outcome})
                return
            if method == "user-question/ask":
                question_id = str(params.get("requestId") or "")
                if question_id and question_id in self._answered_questions:
                    await self._respond_error(request_id, -32602, "duplicate requestId")
                    return
                if question_id:
                    self._answered_questions.add(question_id)
                handler = self.question_handler
                answer = await handler(params) if handler is not None else {"cancelled": True}
                await self._respond(request_id, answer)
                return
            await self._respond_error(request_id, -32601, f"unsupported method {method}")
        except Exception as exc:  # noqa: BLE001 — an inbound handler must not kill the reader
            logger.warning("DeepSeekExecutor: %s handler failed: %s", method, exc)
            await self._respond_error(request_id, -32603, describe_exception(exc))

    # ── consumption ─────────────────────────────────────────────────────────
    async def next_event_with_seq(
        self, timeout: float = _TURN_IDLE_TIMEOUT_S
    ) -> tuple[int, _JsonObject] | None:
        """The next notification with its wire sequence, or ``None`` on EOF/timeout."""
        try:
            return await asyncio.wait_for(self._events.get(), timeout=timeout)
        except TimeoutError:
            return None

    async def next_event(self, timeout: float = _TURN_IDLE_TIMEOUT_S) -> _JsonObject | None:
        """The next notification, or ``None`` on EOF or idle timeout."""
        stamped = await self.next_event_with_seq(timeout=timeout)
        return None if stamped is None else stamped[1]

    def at_eof(self) -> bool:
        """Whether the transport is finished, as opposed to merely idle."""
        return self._transport_error is not None

    @property
    def transport_error(self) -> HarnessTransportClosed | None:
        return self._transport_error

    def stderr_tail(self) -> str:
        return " ".join(self._stderr_lines[-5:]).strip()

    def has_pending_inbound_requests(self) -> bool:
        """Whether an inbound decision task is still running."""
        return bool(self._request_tasks)

    async def drain_inbound_requests(self) -> None:
        """Wait for any in-flight inbound decision handlers to finish."""
        if self._request_tasks:
            await asyncio.gather(*tuple(self._request_tasks), return_exceptions=True)

    async def close(self, *, remove_tmp_dir: bool = True) -> None:
        """Stop the subprocess and release its transport and scratch files."""
        self._note_closed("dsh session closed")
        for task in (self._read_task, self._stderr_task, *tuple(self._request_tasks)):
            if task is not None:
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._read_task = None
        self._stderr_task = None
        self._request_tasks.clear()
        process = self.process
        if process is not None:
            with contextlib.suppress(Exception):
                await terminate_subprocess(
                    process,
                    terminate_timeout=_RPC_CLOSE_REAP_TIMEOUT_S,
                    kill_timeout=_RPC_CLOSE_KILL_TIMEOUT_S,
                    label="dsh",
                )
            close_subprocess_transport(process)
            self.process = None
        if remove_tmp_dir and self._tmp_dir is not None:
            shutil.rmtree(self._tmp_dir, ignore_errors=True)
        self._tmp_dir = None


@dataclass
class _DeepSeekSessionState:
    """Per-Omnigent-session subprocess and the facts that justify reusing it."""

    rpc: _DeepSeekRpcSession | None = None
    starting_rpc: _DeepSeekRpcSession | None = None
    tmp_dir: str | None = None
    system_prompt: str | None = None
    provider: str | None = None
    model: str | None = None
    effort: str | None = None
    max_tokens: int | None = None
    dsh_session_id: str | None = None
    has_prompted: bool = False
    abort_requested: bool = False
    turn_active: bool = False
    in_flight_followups: int = 0
    followups_settled: asyncio.Event = field(default_factory=asyncio.Event)

    def __post_init__(self) -> None:
        self.followups_settled.set()


class DeepSeekExecutor(Executor):
    """Run a turn through ``dsh --profile sdk``.

    :param dsh_path: Binary override; resolved off ``PATH`` when absent.
    :param cwd: Workspace directory recorded on every session.
    :param env: Complete child environment; built from the allowlist when
        absent, so host secrets never reach the child.
    :param model: Model pinned by the agent spec.
    :param route: Pre-resolved model route; derived from the environment when
        absent.
    :param omnigent_mcp: Whether to bridge Omnigent's own tools over MCP.
    :param session_factory: Test seam replacing the RPC session.
    """

    def __init__(
        self,
        *,
        dsh_path: str | None = None,
        cwd: str | None = None,
        env: Mapping[str, str] | None = None,
        model: str | None = None,
        route: DeepSeekRoute | None = None,
        omnigent_mcp: bool = True,
        os_env: OSEnvSpec | None = None,
        session_factory: Callable[[], _DeepSeekRpcSession] | None = None,
    ) -> None:
        reject_unsupported_harness_sandbox(os_env, "DeepSeek")
        self._os_env = os_env
        self._dsh_path = dsh_path
        self._cwd = cwd
        self._env = dict(env) if env is not None else None
        self._model = model
        self._route = route
        self._session_factory = session_factory
        self._session_states: dict[str, _DeepSeekSessionState] = {}
        self._observed_tool_args: dict[str, _JsonObject] = {}
        self._observed_session_calls: dict[str, set[str]] = {}
        self._mcp = OmnigentAcpMcp(label="deepseek") if omnigent_mcp else None
        # Installed by the harness adapter on the first turn.
        self._tool_executor: _ToolExecutor | None = None
        self._elicitation_handler: _ElicitationHandler | None = None
        self._ask_question_handler: _AskQuestionHandler | None = None

    # ── declared capabilities ───────────────────────────────────────────────
    def supports_streaming(self) -> bool:
        """``dsh`` commits one assistant message per step, not token deltas."""
        return True

    def supports_tool_calling(self) -> bool:
        return True

    def handles_tools_internally(self) -> bool:
        """``dsh`` runs tools itself, including Omnigent's over MCP."""
        return True

    def supports_live_message_queue(self) -> bool:
        return True

    def preserves_message_content_blocks(self) -> bool:
        return True

    def resumes_after_interrupt(self) -> bool:
        return True

    # ── turn ────────────────────────────────────────────────────────────────
    def _session_key(self, messages: Sequence[Message]) -> str:
        if messages:
            last = messages[-1]
            key = last.get("session_id")
            if isinstance(key, str) and key:
                return key
            metadata = last.get("metadata")
            if isinstance(metadata, dict):
                nested = metadata.get("session_id")
                if isinstance(nested, str) and nested:
                    return nested
        return "__default__"

    async def run_turn(
        self,
        messages: list[Message],
        tools: list[ToolSpec],
        system_prompt: str,
        config: ExecutorConfig | None = None,
    ) -> AsyncIterator[ExecutorEvent]:
        """Send one prompt and translate the session stream it produces."""
        session_key = self._session_key(messages)
        route = (self._route or self._resolve_env_route()).with_model(
            (config.model if config else None) or self._model
        )
        try:
            if route.mounts_provider and not route.model.strip():
                raise ValueError(
                    "DeepSeek gateway route requires an explicit model ID (set executor.model, "
                    "provider openai.models.default, or HARNESS_DEEPSEEK_MODEL)."
                )
            extra = (config.extra or {}) if config else {}
            effort = _effort_for_dsh(extra.get("reasoning_effort"), gateway=route.mounts_provider)
            max_tokens = _resolve_turn_max_tokens(config, route)
        except ValueError as exc:
            yield ExecutorError(message=str(exc), retryable=False)
            return
        try:
            state, rpc, is_first_turn = await self._ensure_session(
                session_key=session_key,
                system_prompt=system_prompt,
                route=route,
                tools=tools,
                effort=effort,
                max_tokens=max_tokens,
            )
        except ImportError:
            raise
        except Exception as exc:  # noqa: BLE001 — startup boundary
            # Startup/handshake failed before any prompt could be transmitted.
            yield ExecutorError(
                message=f"Failed to start dsh: {describe_exception(exc)}",
                undelivered=isinstance(exc, HarnessTransportClosed),
                retryable=isinstance(exc, HarnessTransportClosed),
            )
            return

        prompt = build_prompt(
            messages,
            is_first_turn=is_first_turn,
            after_interrupt=state.abort_requested,
        )
        try:
            blocks = _split_prompt_content(prompt)
        except Exception as exc:  # noqa: BLE001 — prompt-prep boundary
            yield ExecutorError(
                message=f"Failed to prepare prompt for dsh: {describe_exception(exc)}"
            )
            return
        if not blocks:
            yield TurnComplete(response=None)
            return

        # Consume the pending interrupt before the write: the prompt already
        # carries its marker, and an interrupt that lands while the write is
        # parked belongs to this turn.
        consumed_abort = state.abort_requested
        state.abort_requested = False
        state.turn_active = True
        rpc.mark_turn_start()
        try:
            ack_seq, _ = await rpc.request_with_seq(
                "session/prompt",
                {"sessionId": state.dsh_session_id, "contentBlocks": blocks},
            )
            rpc.last_prompt_ack_seq = max(rpc.last_prompt_ack_seq, ack_seq)
            state.has_prompted = True
        except asyncio.CancelledError:
            state.turn_active = False
            await self._evict(session_key, rpc)
            raise
        except Exception as exc:  # noqa: BLE001 — delivery boundary
            state.turn_active = False
            if consumed_abort and not state.abort_requested:
                state.abort_requested = True
            undelivered = isinstance(exc, HarnessTransportClosed) and exc.replay_safe
            await self._evict(session_key, rpc)
            yield ExecutorError(
                message=f"Failed to send prompt to dsh: {describe_exception(exc)}",
                undelivered=undelivered,
                retryable=True,
                preserve_session=state.abort_requested,
            )
            return

        try:
            async for event in self._stream_turn(session_key, state, rpc, tools, route):
                yield event
        except asyncio.CancelledError:
            await self._evict(session_key, rpc)
            raise

    async def _stream_turn(
        self,
        session_key: str,
        state: _DeepSeekSessionState,
        rpc: _DeepSeekRpcSession,
        tools: Sequence[ToolSpec],
        route: DeepSeekRoute,
    ) -> AsyncIterator[ExecutorEvent]:
        """Translate notifications until the agent reports itself idle."""
        response_text: list[str] = []
        usages: list[dict[str, int]] = []
        tool_names = {str(tool.get("name")) for tool in tools if tool.get("name")}
        observed: dict[str, str] = {}
        compaction_summary: tuple[str, int] | None = None
        turn_error: str | None = None

        try:
            while True:
                stamped = await rpc.next_event_with_seq()
                if stamped is None:
                    if rpc.at_eof():
                        error = rpc.transport_error
                        await self._evict(session_key, rpc)
                        yield ExecutorError(
                            message=str(error) if error else "dsh closed its transport",
                            undelivered=bool(error and error.replay_safe),
                            retryable=True,
                            preserve_session=state.abort_requested,
                            usage=_accumulate_usage(usages),
                        )
                        return
                    continue
                frame_seq, frame = stamped

                method = str(frame.get("method") or "")
                params = frame.get("params")
                params = params if isinstance(params, dict) else {}

                if method == "session.status":
                    # A whole-agent transition, and the runtime reports every
                    # session: a child subagent going idle must not end this turn.
                    if (
                        params.get("sessionId") == state.dsh_session_id
                        and params.get("status") == "idle"
                    ):
                        if state.in_flight_followups > 0:
                            await state.followups_settled.wait()
                        if frame_seq < rpc.last_prompt_ack_seq:
                            # Emitted before an accepted follow-up prompt woke the
                            # session again; wait for the follow-up's own idle.
                            continue
                        state.turn_active = False
                        await rpc.drain_inbound_requests()
                        break
                    continue
                if method == "subagent.started":
                    yield SubAgentStarted(
                        child_key=str(params.get("childSessionId") or ""),
                        title="dsh subagent",
                        task="",
                    )
                    continue
                if method == "subagent.finished":
                    yield SubAgentCompleted(
                        child_key=str(params.get("childSessionId") or ""),
                        ok=str(params.get("status") or "") == "ok",
                        summary=_blocks_text(params.get("lastAssistantMessage")),
                    )
                    continue
                if method != "session.event":
                    continue

                if params.get("sessionId") != state.dsh_session_id:
                    continue  # another session in the same runtime, including children
                event = params.get("event")
                if not isinstance(event, dict):
                    continue
                kind = str(event.get("type") or "")
                data = event.get("data")
                data = data if isinstance(data, dict) else {}

                if kind == "assistant/message":
                    for chunk in self._translate_assistant(data):
                        yield chunk
                    text = _assistant_text(data)
                    if text:
                        response_text.append(text)
                    usage = _usage_from_dsh(data.get("usage"))
                    if usage is not None:
                        usages.append(usage)
                    continue
                if kind == "tool/call":
                    call_id = str(data.get("callId") or "")
                    name = str(data.get("name") or "")
                    if not call_id or not name:
                        continue
                    args = _decode_tool_arguments(data.get("arguments"))
                    bare = _strip_mcp_prefix(name)
                    observed[call_id] = bare
                    self._observed_tool_args[call_id] = args
                    yield ToolCallRequest(
                        name=bare,
                        args=args,
                        metadata={
                            "call_id": call_id,
                            "internally_executed": bare not in tool_names,
                        },
                    )
                    continue
                if kind == "tool/result":
                    message = data.get("message")
                    message = message if isinstance(message, dict) else {}
                    call_id = str(message.get("toolCallId") or "")
                    if not call_id:
                        continue
                    if not rpc.has_pending_inbound_requests():
                        self._observed_tool_args.pop(call_id, None)
                    is_error = bool(message.get("isError"))
                    result = message.get("content")
                    error = data.get("error")
                    status = ToolCallStatus.ERROR if is_error else ToolCallStatus.SUCCESS
                    if is_error and _is_policy_block(error, result):
                        status = ToolCallStatus.BLOCKED
                    yield ToolCallComplete(
                        name=observed.get(call_id, "tool"),
                        status=status,
                        result=result,
                        error=json.dumps(error) if is_error and error else "",
                        metadata={"call_id": call_id},
                    )
                    continue
                if kind == "compaction/start":
                    yield CompactionStarted()
                    continue
                if kind == "compaction/summary":
                    summary = _blocks_text(data.get("summary"))
                    compaction_summary = (summary, _as_int(data.get("shadowedTokenCount")))
                    usage = _usage_from_dsh(data.get("usage"))
                    if usage is not None:
                        usages.append(usage)
                    continue
                if kind == "compaction/end":
                    if data.get("error"):
                        logger.debug("DeepSeekExecutor: compaction failed: %s", data.get("error"))
                    elif compaction_summary is not None:
                        summary, tokens = compaction_summary
                        yield CompactionComplete(
                            summary=summary,
                            token_count=tokens,
                            model=route.model,
                            compacted_messages=None,
                        )
                    compaction_summary = None
                    continue
                if kind == "turn/end":
                    reason = data.get("reason")
                    reason = reason if isinstance(reason, dict) else {}
                    kind_of_end = str(reason.get("kind") or "completed")
                    if kind_of_end == "error":
                        turn_error = json.dumps(reason.get("error") or "dsh reported a turn error")
                    elif kind_of_end == "aborted":
                        turn_error = None
                    continue
        finally:
            state.turn_active = False
            session_calls = self._observed_session_calls.pop(state.dsh_session_id or "", set())
            for call_id in (*observed, *session_calls):
                self._observed_tool_args.pop(call_id, None)

        usage = _accumulate_usage(usages)
        if turn_error is not None:
            yield ExecutorError(
                message=f"dsh turn failed: {turn_error}", usage=usage, retryable=True
            )
            return
        _notify_usage_from_dict(model=route.model, usage=usage)
        yield TurnComplete(
            response="\n".join(response_text) if response_text else None,
            usage=usage,
        )

    def _translate_assistant(self, data: Mapping[str, object]) -> list[ExecutorEvent]:
        """One committed assistant message becomes its reasoning and text events.

        ``data.stream`` repeats the same content for replay, so only
        ``message.content`` is rendered.
        """
        message = data.get("message")
        message = message if isinstance(message, Mapping) else {}
        content = message.get("content")
        events: list[ExecutorEvent] = []
        if not isinstance(content, list):
            return events
        for block in content:
            if not isinstance(block, Mapping):
                continue
            text = block.get("text")
            if not isinstance(text, str) or not text:
                continue
            if block.get("type") == "reasoning":
                events.append(ReasoningChunk(delta=text, event_type="reasoning_text"))
            elif block.get("type") == "text":
                events.append(TextChunk(text=text))
        return events

    # ── session lifecycle ───────────────────────────────────────────────────
    def _resolve_env_route(self) -> DeepSeekRoute:
        source = self._env if self._env is not None else os.environ
        return resolve_route(
            model=self._model,
            base_url=source.get("DEEPSEEK_BASE_URL"),
            api_key=source.get("DEEPSEEK_API_KEY"),
        )

    async def _ensure_session(
        self,
        *,
        session_key: str,
        system_prompt: str,
        route: DeepSeekRoute,
        tools: Sequence[ToolSpec],
        effort: str | None,
        max_tokens: int | None,
    ) -> tuple[_DeepSeekSessionState, _DeepSeekRpcSession, bool]:
        """Reuse a live subprocess for this session, or spawn and handshake one."""
        state = self._session_states.setdefault(session_key, _DeepSeekSessionState())
        rpc = state.rpc
        alive = (
            rpc is not None
            and rpc.process is not None
            and getattr(rpc.process, "returncode", None) is None
            and not rpc.at_eof()
        )
        if (
            alive
            and rpc is not None
            and state.system_prompt == system_prompt
            and state.provider == route.provider
            and state.model == route.model
            and state.effort == effort
            and state.max_tokens == max_tokens
        ):
            return state, rpc, not state.has_prompted
        if rpc is not None:
            if alive:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(rpc.request("shutdown"), _RPC_CLOSE_REAP_TIMEOUT_S)
            await rpc.close(remove_tmp_dir=False)
            if state.rpc is not rpc:
                # An interrupt or close took the session meanwhile: do not respawn.
                raise HarnessTransportClosed(
                    "dsh session closed while rotating subprocess", replay_safe=True
                )
            state.rpc = None

        dsh_path = self._dsh_path or _find_dsh_cli()
        if not dsh_path:
            raise ImportError(
                "DeepSeekExecutor requires the 'dsh' CLI on PATH. "
                "Install it with: npm install -g @deepseek-ai/dsh"
            )

        env = (
            dict(self._env)
            if self._env is not None
            else _clean_dsh_env(declared_passthrough(self._os_env))
        )
        if route.mounts_provider:
            # pi-ai reads its key from the environment even for a keyless
            # endpoint, so an empty route still gets a placeholder.
            env[_GATEWAY_KEY_ENV] = route.api_key or "omnigent-local"
        created_tmp_dir = False
        if state.tmp_dir is None or not os.path.isdir(state.tmp_dir):
            state.tmp_dir = tempfile.mkdtemp(prefix="omnigent_dsh_")
            created_tmp_dir = True
        tmp_dir = state.tmp_dir
        env["DSH_HOME"] = self._session_dsh_home(tmp_dir, env)

        session = self._session_factory() if self._session_factory else _DeepSeekRpcSession()
        session.approval_handler = self._answer_approval
        session.question_handler = self._answer_question
        session.event_observer = self._observe_rpc_event
        overlay = build_session_overlay(
            route=route,
            instructions=system_prompt or None,
            mcp_servers=mcp_server_rows(self._mcp_servers(tools)),
            reasoning=effort is not None,
            max_tokens_override=max_tokens,
        )
        overlay_path = _write_overlay(tmp_dir, overlay)
        params: _JsonObject = {
            "cwd": self._cwd or os.getcwd(),
            "provider": route.provider,
            "model": route.model,
            "approvalRequests": True,
            "capabilities": {"userQuestions": True},
        }
        if effort is not None:
            params["reasoningEffort"] = effort
        if max_tokens:
            params["maxTokens"] = int(max_tokens)
        state.starting_rpc = session
        try:
            await session.start(
                dsh_path=dsh_path,
                overlay_path=overlay_path,
                env=env,
                cwd=self._cwd,
                tmp_dir=tmp_dir,
            )
            await asyncio.wait_for(session.request("initialize", params), _HANDSHAKE_TIMEOUT_S)
        except BaseException:
            await session.close(remove_tmp_dir=created_tmp_dir)
            if state.starting_rpc is session:
                state.starting_rpc = None
            if created_tmp_dir and state.tmp_dir == tmp_dir:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                state.tmp_dir = None
            raise

        if state.starting_rpc is not session:
            await session.close(remove_tmp_dir=created_tmp_dir)
            raise HarnessTransportClosed(
                "dsh session closed during initialization", replay_safe=True
            )
        state.starting_rpc = None
        state.rpc = session
        state.system_prompt = system_prompt
        state.provider = route.provider
        state.model = route.model
        state.effort = effort
        state.max_tokens = max_tokens
        state.has_prompted = False
        try:
            resumed = await self._resume_if_stored(session, state)
        except BaseException:
            await self._evict(session_key, session)
            raise
        return state, session, not resumed

    async def _resume_if_stored(
        self, session: _DeepSeekRpcSession, state: _DeepSeekSessionState
    ) -> bool:
        """Reattach a stored ``dsh`` session; a fresh id rebuilds cold."""
        if state.dsh_session_id is None:
            state.dsh_session_id = f"omnigent-{uuid.uuid4().hex}"
            return False
        try:
            await session.request("session/resume", {"sessionId": state.dsh_session_id})
            state.has_prompted = True
            return True
        except Exception as exc:  # noqa: BLE001 — a missing session rebuilds cold
            logger.debug("DeepSeekExecutor: resume declined, rebuilding cold: %s", exc)
            state.dsh_session_id = f"omnigent-{uuid.uuid4().hex}"
            state.has_prompted = False
            return False

    def _session_dsh_home(self, tmp_dir: str, env: Mapping[str, str]) -> str:
        """A session-private ``DSH_HOME`` that borrows stored credentials.

        The user's own ``profiles/sdk`` tree is never written to; only
        credential files are linked in.
        """
        home = os.path.join(tmp_dir, "dsh-home")
        os.makedirs(home, exist_ok=True)
        home_dir = env.get("HOME", str(pathlib.Path.home()))
        source = env.get("DSH_HOME") or os.path.join(home_dir, ".dsh")
        for name in ("credentials.json", "auth.json", "account.json"):
            origin = os.path.join(source, name)
            if os.path.isfile(origin):
                with contextlib.suppress(OSError):
                    os.symlink(origin, os.path.join(home, name))
        return home

    def _mcp_servers(self, tools: Sequence[ToolSpec]) -> list[_JsonObject]:
        """Omnigent's own tools, as MCP server declarations for the overlay."""
        if self._mcp is None:
            return []
        # The relay types its callback as the two-argument form; the adapter's
        # bridge accepts the call id as a keyword, which this protocol records.
        executor = cast(Any, self._tool_executor)  # type: ignore[explicit-any]
        return self._mcp.session_new_servers(
            tools=[dict(tool) for tool in tools],
            tool_executor=executor,
            loop=asyncio.get_running_loop(),
        )

    async def _evict(self, session_key: str, rpc: _DeepSeekRpcSession) -> None:
        """Drop *rpc* so frames it still emits cannot reach the next turn."""
        state = self._session_states.get(session_key)
        if state is not None and state.rpc is rpc:
            state.rpc = None
            state.has_prompted = False
        await rpc.close(remove_tmp_dir=False)

    # ── inbound decisions ───────────────────────────────────────────────────
    def _observe_rpc_event(self, frame: Mapping[str, object]) -> None:
        """Record decoded ``tool/call`` arguments as soon as the wire frame arrives."""
        if frame.get("method") != "session.event":
            return
        params = frame.get("params")
        if not isinstance(params, Mapping):
            return
        event = params.get("event")
        if not isinstance(event, Mapping) or event.get("type") != "tool/call":
            return
        data = event.get("data")
        if not isinstance(data, Mapping):
            return
        call_id = str(data.get("callId") or "")
        name = str(data.get("name") or "")
        if not call_id or not name:
            return
        self._observed_tool_args[call_id] = _decode_tool_arguments(data.get("arguments"))
        session_id = str(params.get("sessionId") or "")
        if session_id:
            self._observed_session_calls.setdefault(session_id, set()).add(call_id)

    async def _answer_approval(self, params: Mapping[str, object]) -> str:
        """Answer ``approval/request`` through Omnigent's policy and web card."""
        tool_name = _strip_mcp_prefix(str(params.get("toolName") or "tool"))
        call_id = str(params.get("callId") or "")
        observed_args = self._observed_tool_args.get(call_id)
        arguments: _JsonObject = dict(observed_args) if observed_args else {}
        tool_input: _JsonObject = {"call_id": params.get("callId"), "reason": params.get("reason")}
        handler = self._elicitation_handler
        evaluator = getattr(self, "_policy_evaluator", None)
        if evaluator is not None:
            action: str | None
            try:
                verdict = await evaluator(
                    "PHASE_TOOL_CALL", {"name": tool_name, "arguments": arguments}
                )
                action = getattr(verdict, "action", None)
            except Exception as exc:  # noqa: BLE001 — fail open to elicitation
                logger.warning(
                    "DeepSeekExecutor: TOOL_CALL policy eval failed for %s: %s", tool_name, exc
                )
                action = None
            if action == "POLICY_ACTION_DENY":
                logger.info("DeepSeekExecutor: permission denied by policy: tool=%s", tool_name)
                return _APPROVAL_REJECT
            if action == "POLICY_ACTION_ASK" and handler is None:
                logger.warning(
                    "DeepSeekExecutor: TOOL_CALL policy ASK with no elicitation handler; "
                    "rejecting %s",
                    tool_name,
                )
                return _APPROVAL_REJECT
        if handler is None:
            # Nothing can ask the user, and only allowed-once permits the call.
            logger.info("DeepSeekExecutor: no elicitation handler; rejecting %s", tool_name)
            return _APPROVAL_REJECT
        card_input: _JsonObject = {
            **arguments,
            **{k: v for k, v in tool_input.items() if v is not None and k not in arguments},
        }
        try:
            approved = await handler(tool_name, card_input)
        except asyncio.CancelledError:
            return _APPROVAL_CANCEL
        return _APPROVAL_ALLOW if approved else _APPROVAL_REJECT

    async def _answer_question(self, params: Mapping[str, object]) -> _JsonObject:
        """Answer ``user-question/ask`` with one entry per question id."""
        questions = params.get("questions")
        questions = questions if isinstance(questions, list) else []
        handler = self._ask_question_handler
        if handler is None or not questions:
            return {"cancelled": True}
        try:
            raw = await handler({"questions": questions})
        except asyncio.CancelledError:
            return {"cancelled": True}
        except Exception as exc:  # noqa: BLE001 — a failed card is a dismissal
            logger.warning("DeepSeekExecutor: question card failed: %s", exc)
            return {"cancelled": True}
        answers = _answers_for_questions(raw, questions)
        return {"answers": answers} if answers else {"cancelled": True}

    # ── control ─────────────────────────────────────────────────────────────
    async def interrupt_session(self, session_key: str) -> bool:
        """Stop the running turn.

        The SDK wire has no prompt-cancel method, so the subprocess is dropped
        and the next turn replays history with the interruption marker.

        Idempotent: an already-interrupted session answers ``True`` even though
        its subprocess is gone, so a second request cannot be read as "the
        interrupt failed" and make the adapter abandon the executor.
        """
        state = self._session_states.get(session_key)
        if state is None:
            return False
        if state.rpc is None and state.starting_rpc is None:
            return state.abort_requested
        state.abort_requested = True
        try:
            await self.close_session(session_key)
            return True
        except Exception as exc:  # noqa: BLE001 — close failures surface as False
            logger.debug("DeepSeekExecutor: session close after interrupt failed: %s", exc)
            return False

    async def enqueue_session_message(self, session_key: str, content: object) -> bool:
        """Queue a mid-turn message; ``dsh`` runs it as its own later turn."""
        state = self._session_states.get(session_key)
        if (
            state is None
            or not state.turn_active
            or state.rpc is None
            or state.dsh_session_id is None
        ):
            return False
        if not isinstance(content, (str, Sequence)):
            return False
        try:
            blocks = _split_prompt_content(content)
        except ValueError as exc:
            logger.debug("DeepSeekExecutor: rejecting unsupported followup content: %s", exc)
            return False
        if not blocks:
            return False
        state.in_flight_followups += 1
        state.followups_settled.clear()
        try:
            rpc = state.rpc
            if not state.turn_active or rpc is None:
                return False
            ack_seq, _ = await rpc.request_with_seq(
                "session/prompt",
                {
                    "sessionId": state.dsh_session_id,
                    "contentBlocks": blocks,
                },
            )
            if state.rpc is not rpc:
                return False
            rpc.last_prompt_ack_seq = max(rpc.last_prompt_ack_seq, ack_seq)
            return True
        except Exception as exc:  # noqa: BLE001 — steering is best-effort
            logger.debug("DeepSeekExecutor: followup delivery failed: %s", exc)
            return False
        finally:
            state.in_flight_followups -= 1
            if state.in_flight_followups <= 0:
                state.in_flight_followups = 0
                state.followups_settled.set()

    async def close_session(self, session_key: str) -> None:
        """Shut the subprocess for one Omnigent session."""
        state = self._session_states.get(session_key)
        if state is None:
            return
        rpc, state.rpc = state.rpc, None
        starting_rpc, state.starting_rpc = state.starting_rpc, None
        tmp_dir, state.tmp_dir = state.tmp_dir, None
        state.has_prompted = False
        if rpc is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(rpc.request("shutdown"), _RPC_CLOSE_REAP_TIMEOUT_S)
            await rpc.close(remove_tmp_dir=True)
        if starting_rpc is not None and starting_rpc is not rpc:
            await starting_rpc.close(remove_tmp_dir=True)
        if tmp_dir is not None:
            shutil.rmtree(tmp_dir, ignore_errors=True)

    async def close(self) -> None:
        """Shut every session and release the MCP bridge."""
        for session_key in list(self._session_states):
            with contextlib.suppress(Exception):
                await self.close_session(session_key)
        self._session_states.clear()
        self._observed_tool_args.clear()
        self._observed_session_calls.clear()
        if self._mcp is not None:
            self._mcp.close()


def _strip_mcp_prefix(name: str) -> str:
    """``mcp__<server>__<tool>`` to the bare tool name the UI shows."""
    if name.startswith("mcp__"):
        parts = name.split("__", 2)
        if len(parts) == 3:
            return parts[2]
    return name


def _decode_tool_arguments(raw: object) -> _JsonObject:
    """``tool/call.arguments`` is the model's raw JSON string."""
    if isinstance(raw, dict):
        return dict(raw)
    if isinstance(raw, str) and raw.strip():
        with contextlib.suppress(json.JSONDecodeError):
            decoded = json.loads(raw)
            if isinstance(decoded, dict):
                return decoded
    return {}


def _assistant_text(data: Mapping[str, object]) -> str:
    """The visible text of one committed assistant message."""
    message = data.get("message")
    message = message if isinstance(message, Mapping) else {}
    return _blocks_text(message.get("content"))


def _blocks_text(blocks: object) -> str:
    """Join the ``text`` of plain text blocks, ignoring reasoning."""
    if not isinstance(blocks, list):
        return ""
    return "\n".join(
        str(block.get("text", ""))
        for block in blocks
        if isinstance(block, Mapping) and block.get("type") == "text" and block.get("text")
    )


def _is_policy_block(error: object, result: object) -> bool:
    """Whether a failed tool result is an Omnigent policy or approval denial."""
    markers = ('"blocked"', "APPROVAL_REJECTED", "SANDBOX_ESCALATION_REJECTED")
    for candidate in (error, result):
        if isinstance(candidate, Mapping) and (
            candidate.get("blocked")
            or candidate.get("code") in ("APPROVAL_REJECTED", "SANDBOX_ESCALATION_REJECTED")
        ):
            return True
        if isinstance(candidate, str) and any(m in candidate for m in markers):
            return True
        if isinstance(candidate, list):
            for block in candidate:
                if isinstance(block, Mapping) and any(
                    m in str(block.get("text", "")) for m in markers
                ):
                    return True
    return False


def _coerce_selected(value: object) -> list[str]:
    """Normalize a single or multi-choice selection into a list of strings."""
    if value is None:
        return []
    if isinstance(value, list):
        return [str(item) for item in value if item is not None and str(item)]
    text = str(value)
    return [text] if text else []


def _answers_for_questions(raw: object, questions: Sequence[object]) -> list[_JsonObject]:
    """Shape a card result into one answer per question id.

    The real :class:`ExecutorAdapter` ask-question callback returns
    ``{"questions": ..., "answers": {question_text: selection}}`` on accept
    and a plain dismissal string on cancel/decline. Non-mapping results,
    explicit ``{"cancelled": True}``, or mappings carrying no matching
    selections return ``[]`` so the caller responds with ``{"cancelled": True}``.
    """
    if not isinstance(raw, Mapping) or raw.get("cancelled") is True:
        return []

    question_rows: list[tuple[str, Mapping[str, object]]] = []
    text_to_id: dict[str, str] = {}
    for question in questions:
        if not isinstance(question, Mapping):
            continue
        question_id = question.get("id")
        if not isinstance(question_id, str) or not question_id:
            continue
        question_rows.append((question_id, question))
        for field_name in ("question", "prompt", "header"):
            label = question.get(field_name)
            if isinstance(label, str) and label and label not in text_to_id:
                text_to_id[label] = question_id

    valid_ids = {qid for qid, _ in question_rows}
    supplied: dict[str, _JsonObject] = {}
    entries = raw.get("answers")
    if isinstance(entries, list):
        for entry in entries:
            if isinstance(entry, Mapping) and isinstance(entry.get("id"), str):
                qid = str(entry["id"])
                if qid in valid_ids:
                    supplied[qid] = dict(entry)
    elif isinstance(entries, Mapping):
        for key, value in entries.items():
            if not isinstance(key, str):
                continue
            qid = key if key in valid_ids else text_to_id.get(key)
            if qid is None:
                continue
            supplied[qid] = {"id": qid, "selected": _coerce_selected(value)}
    elif "answers" not in raw:
        for key, value in raw.items():
            if not isinstance(key, str) or key == "questions":
                continue
            qid = key if key in valid_ids else text_to_id.get(key)
            if qid is None:
                continue
            supplied[qid] = {"id": qid, "selected": _coerce_selected(value)}

    if not supplied:
        return []

    answers: list[_JsonObject] = []
    for question_id, _ in question_rows:
        entry = supplied.get(question_id, {"id": question_id, "selected": []})
        answer: _JsonObject = {
            "id": question_id,
            "selected": _coerce_selected(entry.get("selected", [])),
        }
        custom = entry.get("custom")
        if isinstance(custom, str) and custom:
            answer["custom"] = custom
        answers.append(answer)
    return answers

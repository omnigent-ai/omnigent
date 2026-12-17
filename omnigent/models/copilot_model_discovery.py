"""Live model discovery for GitHub Copilot via ``CopilotClient.list_models()``."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import threading
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any

from cachetools import TTLCache

from omnigent.models.model_metadata import (
    ModelCapability,
    ModelMetadata,
    ModelReasoningMetadata,
    ModelReasoningMode,
)

_logger = logging.getLogger(__name__)

_DISCOVERY_CACHE_TTL_S = 300.0
_DISCOVERY_TIMEOUT_S = 20.0

_cache_lock = threading.Lock()
_model_cache: TTLCache[tuple[str | None, str], tuple[CopilotDiscoveredModel, ...]] = TTLCache(
    maxsize=16, ttl=_DISCOVERY_CACHE_TTL_S
)
_background_cleanup_tasks: set[asyncio.Task[Any]] = set()  # type: ignore[explicit-any]


@dataclass(frozen=True)
class CopilotDiscoveredModel:
    """Normalized metadata for one model returned by ``CopilotClient.list_models()``."""

    id: str
    name: str
    vendor: str | None = None
    supported_reasoning_efforts: tuple[str, ...] = ()
    default_reasoning_effort: str | None = None
    supports_vision: bool = False
    supports_reasoning_effort: bool = False
    supports_tool_calls: bool | None = None
    max_context_window_tokens: int | None = None
    max_output_tokens: int | None = None
    max_prompt_tokens: int | None = None
    policy_state: str | None = None

    def to_dict(self) -> dict[str, object]:
        """Serialize to a JSON-friendly dictionary."""
        return {
            "id": self.id,
            "name": self.name,
            "vendor": self.vendor,
            "supported_reasoning_efforts": list(self.supported_reasoning_efforts),
            "default_reasoning_effort": self.default_reasoning_effort,
            "supports_vision": self.supports_vision,
            "supports_reasoning_effort": self.supports_reasoning_effort,
            "supports_tool_calls": self.supports_tool_calls,
            "limits": {
                "max_context_window_tokens": self.max_context_window_tokens,
                "max_output_tokens": self.max_output_tokens,
                "max_prompt_tokens": self.max_prompt_tokens,
            },
            "policy_state": self.policy_state,
        }

    def to_model_metadata(self) -> ModelMetadata:
        """Convert to Omnigent's provider-neutral :class:`ModelMetadata`."""
        supported: set[ModelCapability] = set()
        unsupported: set[ModelCapability] = set()
        if self.supports_vision:
            supported.add(ModelCapability.VISION)
        else:
            unsupported.add(ModelCapability.VISION)
        if self.supports_tool_calls is True:
            supported.add(ModelCapability.TOOL_USE)
        elif self.supports_tool_calls is False:
            unsupported.add(ModelCapability.TOOL_USE)
        reasoning: ModelReasoningMetadata | None = None
        if self.supports_reasoning_effort or self.supported_reasoning_efforts:
            supported.add(ModelCapability.REASONING)
            reasoning = ModelReasoningMetadata(
                modes=frozenset({ModelReasoningMode.ADAPTIVE}),
                efforts=frozenset(self.supported_reasoning_efforts),
            )
        context_window = (
            self.max_context_window_tokens
            if self.max_context_window_tokens and self.max_context_window_tokens > 0
            else None
        )
        max_output = (
            self.max_output_tokens
            if self.max_output_tokens and self.max_output_tokens > 0
            else None
        )
        return ModelMetadata(
            supported_capabilities=frozenset(supported),
            unsupported_capabilities=frozenset(unsupported),
            context_window=context_window,
            max_output_tokens=max_output,
            reasoning=reasoning,
        )


def _positive_int(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and value > 0:
        return int(value)
    return None


def normalize_copilot_model(raw: Any) -> CopilotDiscoveredModel | None:  # type: ignore[explicit-any]
    """Normalize an SDK ``copilot.Model`` instance (or dict) to :class:`CopilotDiscoveredModel`."""
    if isinstance(raw, dict):
        model_id = raw.get("id")
        if not isinstance(model_id, str) or not model_id.strip():
            return None
        name = raw.get("name") or model_id
        vendor = raw.get("vendor") if isinstance(raw.get("vendor"), str) else None
        raw_efforts = raw.get("supported_reasoning_efforts") or raw.get(
            "supportedReasoningEfforts"
        )
        efforts = (
            tuple(str(e) for e in raw_efforts if isinstance(e, str) and e)
            if isinstance(raw_efforts, list)
            else ()
        )
        default_effort = raw.get("default_reasoning_effort") or raw.get("defaultReasoningEffort")
        caps = raw.get("capabilities") if isinstance(raw.get("capabilities"), dict) else {}
        supports = caps.get("supports") if isinstance(caps.get("supports"), dict) else {}
        limits = caps.get("limits") if isinstance(caps.get("limits"), dict) else {}
        policy = raw.get("policy") if isinstance(raw.get("policy"), dict) else {}
        policy_state = policy.get("state") if isinstance(policy.get("state"), str) else None
        supports_vision = bool(supports.get("vision", False))
        supports_reasoning = bool(
            supports.get("reasoning_effort", supports.get("reasoningEffort", False))
        ) or bool(efforts)
        raw_tool_calls = supports.get("tool_calls", supports.get("toolCalls"))
        supports_tool_calls = raw_tool_calls if isinstance(raw_tool_calls, bool) else None
        return CopilotDiscoveredModel(
            id=model_id.strip(),
            name=str(name),
            vendor=vendor,
            supported_reasoning_efforts=efforts,
            default_reasoning_effort=str(default_effort)
            if isinstance(default_effort, str)
            else None,
            supports_vision=supports_vision,
            supports_reasoning_effort=supports_reasoning,
            supports_tool_calls=supports_tool_calls,
            max_context_window_tokens=_positive_int(
                limits.get("max_context_window_tokens", limits.get("maxContextWindowTokens"))
            ),
            max_output_tokens=_positive_int(
                limits.get("max_output_tokens", limits.get("maxOutputTokens"))
            ),
            max_prompt_tokens=_positive_int(
                limits.get("max_prompt_tokens", limits.get("maxPromptTokens"))
            ),
            policy_state=policy_state,
        )

    model_id = getattr(raw, "id", None)
    if not isinstance(model_id, str) or not model_id.strip():
        return None
    name = getattr(raw, "name", None) or model_id
    vendor = getattr(raw, "vendor", None)
    raw_efforts = getattr(raw, "supported_reasoning_efforts", None)
    efforts = (
        tuple(str(e) for e in raw_efforts if isinstance(e, str) and e)
        if isinstance(raw_efforts, (list, tuple))
        else ()
    )
    default_effort = getattr(raw, "default_reasoning_effort", None)
    caps = getattr(raw, "capabilities", None)
    supports = getattr(caps, "supports", None) if caps is not None else None
    limits = getattr(caps, "limits", None) if caps is not None else None
    policy = getattr(raw, "policy", None)
    policy_state_val = getattr(policy, "state", None) if policy is not None else None
    policy_state = (
        str(getattr(policy_state_val, "value", policy_state_val))
        if policy_state_val is not None
        else None
    )
    supports_vision = bool(getattr(supports, "vision", False)) if supports is not None else False
    supports_reasoning = (
        bool(getattr(supports, "reasoning_effort", False)) if supports is not None else False
    ) or bool(efforts)
    raw_tool_calls = getattr(supports, "tool_calls", None) if supports is not None else None
    supports_tool_calls = raw_tool_calls if isinstance(raw_tool_calls, bool) else None
    return CopilotDiscoveredModel(
        id=model_id.strip(),
        name=str(name),
        vendor=str(vendor) if isinstance(vendor, str) else None,
        supported_reasoning_efforts=efforts,
        default_reasoning_effort=str(default_effort) if isinstance(default_effort, str) else None,
        supports_vision=supports_vision,
        supports_reasoning_effort=supports_reasoning,
        supports_tool_calls=supports_tool_calls,
        max_context_window_tokens=_positive_int(
            getattr(limits, "max_context_window_tokens", None) if limits is not None else None
        ),
        max_output_tokens=_positive_int(
            getattr(limits, "max_output_tokens", None) if limits is not None else None
        ),
        max_prompt_tokens=_positive_int(
            getattr(limits, "max_prompt_tokens", None) if limits is not None else None
        ),
        policy_state=policy_state,
    )


def _cache_key(github_host: str | None, github_token: str | None) -> tuple[str | None, str]:
    token_digest = (
        hashlib.sha256(github_token.encode("utf-8")).hexdigest()[:16] if github_token else ""
    )
    return (github_host, token_digest)


def clear_copilot_model_cache() -> None:
    """Clear the in-process Copilot model discovery TTL cache."""
    with _cache_lock:
        _model_cache.clear()


async def discover_copilot_models(
    *,
    github_token: str | None = None,
    github_host: str | None = None,
    cwd: str | None = None,
    timeout_s: float = _DISCOVERY_TIMEOUT_S,
    use_cache: bool = True,
) -> tuple[CopilotDiscoveredModel, ...]:
    """Query ``CopilotClient.list_models()`` with off-loop client setup and TTL caching.

    Returns an empty tuple if ``microsoft-copilot-sdk`` is not installed, auth
    fails, or the runtime times out.
    """
    from omnigent.inner.copilot_executor import (
        _ambient_github_token,
        _configured_github_host,
        _runtime_env,
        _safe_stop,
    )

    resolved_host = github_host or _configured_github_host()
    resolved_token = github_token or _ambient_github_token(resolved_host)
    key = _cache_key(resolved_host, resolved_token)
    if use_cache:
        with _cache_lock:
            cached = _model_cache.get(key)
        if cached is not None:
            return cached

    try:
        from copilot import CopilotClient, RuntimeConnection
    except ImportError:
        _logger.debug("Copilot model discovery skipped: microsoft-copilot-sdk is not installed")
        return ()

    resolved_cwd = os.path.abspath(cwd or os.getcwd())
    loop = asyncio.get_running_loop()
    client: Any = None  # type: ignore[explicit-any]
    ctor_future: asyncio.Future[Any] | None = None  # type: ignore[explicit-any]

    def _cleanup_late_client(fut: asyncio.Future[Any]) -> None:  # type: ignore[explicit-any]
        if fut.cancelled():
            return
        if fut.exception() is not None:
            return
        late_client = fut.result()
        if late_client is not None and not loop.is_closed():
            task = loop.create_task(_safe_stop(late_client))
            _background_cleanup_tasks.add(task)
            task.add_done_callback(_background_cleanup_tasks.discard)

    try:
        async with asyncio.timeout(timeout_s):
            ctor_future = loop.run_in_executor(
                None,
                lambda: CopilotClient(
                    mode="coding-agent",
                    runtime=RuntimeConnection.for_spawned_stdio(
                        working_directory=resolved_cwd,
                        env=_runtime_env(resolved_host),
                    ),
                    github={"token": resolved_token},
                    observability={"log_level": "error"},
                ),
            )
            client = await asyncio.shield(ctor_future)
            await client.start()
            raw_models = await client.list_models()
    except Exception as exc:  # noqa: BLE001 — graceful fallback for model discovery
        _logger.debug("Copilot model discovery failed: %s", exc)
        return ()
    finally:
        if client is not None:
            await _safe_stop(client)
        elif ctor_future is not None:
            ctor_future.add_done_callback(_cleanup_late_client)

    normalized: list[CopilotDiscoveredModel] = []
    for item in raw_models or ():
        parsed = normalize_copilot_model(item)
        if parsed is not None:
            normalized.append(parsed)
    result = tuple(normalized)
    if use_cache and result:
        with _cache_lock:
            _model_cache[key] = result
    return result


def discover_copilot_models_sync(
    *,
    github_token: str | None = None,
    github_host: str | None = None,
    cwd: str | None = None,
    timeout_s: float = _DISCOVERY_TIMEOUT_S,
    use_cache: bool = True,
) -> tuple[CopilotDiscoveredModel, ...]:
    """Synchronous wrapper around :func:`discover_copilot_models`."""
    coro = discover_copilot_models(
        github_token=github_token,
        github_host=github_host,
        cwd=cwd,
        timeout_s=timeout_s,
        use_cache=use_cache,
    )
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return asyncio.run(coro)
    pool = ThreadPoolExecutor(max_workers=1)
    try:
        return pool.submit(asyncio.run, coro).result(timeout=timeout_s + 5.0)
    except TimeoutError:
        _logger.debug(
            "Copilot model discovery sync wrapper timed out after %.1fs", timeout_s + 5.0
        )
        return ()
    finally:
        pool.shutdown(wait=False)

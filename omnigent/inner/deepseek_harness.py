"""
``harness: deepseek`` wrap.

Thin module exposing :func:`create_app` — the entrypoint the shared
:mod:`omnigent.runtime.harnesses._runner` invokes after the parent process
resolves ``"deepseek"`` to this module via
:data:`omnigent.runtime.harnesses._HARNESS_MODULES`.

Internally it instantiates
:class:`omnigent.runtime.harnesses._executor_adapter.ExecutorAdapter` around a
:class:`omnigent.inner.deepseek_executor.DeepSeekExecutor` configured from env
vars the parent process sets before spawning. Mirrors the pi wrap
(``pi_harness.py``); see the claude-sdk wrap for the config-flow rationale.

Env vars read at startup:

- ``HARNESS_DEEPSEEK_MODEL``: model id, e.g. ``"deepseek-flash"``. ``None``
  uses the official route's default; a gateway route requires one.
- ``HARNESS_DEEPSEEK_CWD``: the workspace directory recorded on every session;
  falls back to ``OMNIGENT_RUNNER_WORKSPACE``.
- ``HARNESS_DEEPSEEK_BASE_URL``: an OpenAI-compatible API root. Present, it
  selects the gateway route: the session overlay mounts a provider for it and
  attaches compaction to that route.
- ``HARNESS_DEEPSEEK_API_KEY``: the key for that route. Absent, the route is
  treated as keyless (a local vLLM, say) and a placeholder is exported,
  because the provider plugin requires a key variable either way.
- ``HARNESS_DEEPSEEK_WIRE_API``: ``"openai-completions"`` (default) or
  ``"openai-responses"``.
- ``HARNESS_DEEPSEEK_CONTEXT_WINDOW`` / ``HARNESS_DEEPSEEK_MAX_TOKENS``: route
  limits; they also size the compaction headroom.
- ``HARNESS_DEEPSEEK_OMNIGENT_MCP``: ``"0"`` keeps Omnigent's own tools out of
  the session overlay.
- ``HARNESS_DEEPSEEK_OS_ENV``: the serialized OS-environment policy.
- ``OMNIGENT_DSH_PATH``: path to the ``dsh`` binary, read through
  :func:`omnigent.harness_startup_config.resolve_harness_path`.

``DEEPSEEK_API_KEY`` and ``DSH_HOME`` are not read here: they reach the child
through the spawn environment, which is how routes 2 and 3 of the executor's
docstring work.
"""

from __future__ import annotations

import logging
import os

from fastapi import FastAPI

from omnigent.harness_startup_config import resolve_harness_path
from omnigent.inner.datamodel import OSEnvSpec
from omnigent.inner.deepseek_executor import DeepSeekExecutor, resolve_route
from omnigent.inner.executor import Executor
from omnigent.inner.os_env_serialization import resolve_harness_os_env
from omnigent.inner.sandbox import reject_unsupported_harness_sandbox
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

_logger = logging.getLogger(__name__)

# Env-var keys the wrap reads at executor construction time. Centralizing as
# constants so misconfigurations surface as a single grep target.
_ENV_MODEL = "HARNESS_DEEPSEEK_MODEL"
_ENV_CWD = "HARNESS_DEEPSEEK_CWD"
_ENV_BASE_URL = "HARNESS_DEEPSEEK_BASE_URL"
_ENV_API_KEY = "HARNESS_DEEPSEEK_API_KEY"
_ENV_WIRE_API = "HARNESS_DEEPSEEK_WIRE_API"
_ENV_CONTEXT_WINDOW = "HARNESS_DEEPSEEK_CONTEXT_WINDOW"
_ENV_MAX_TOKENS = "HARNESS_DEEPSEEK_MAX_TOKENS"
_ENV_OMNIGENT_MCP = "HARNESS_DEEPSEEK_OMNIGENT_MCP"
_ENV_OS_ENV = "HARNESS_DEEPSEEK_OS_ENV"

# Truthy strings the wrap accepts for boolean env vars. Must match the
# claude-sdk, codex and pi wraps' parsers so operators learn one convention.
_TRUTHY_STRINGS = ("1", "true", "yes")


def _parse_truthy(env_var: str, default: bool) -> bool:
    """Parse a boolean-style env var as the peer wraps do.

    :param env_var: The env-var name.
    :param default: The fallback when unset or empty.
    """
    raw = os.environ.get(env_var, "").strip().lower()
    if not raw:
        return default
    return raw in _TRUTHY_STRINGS


def _parse_positive_int(env_var: str) -> int | None:
    """Read a positive integer env var, warning once on a bad value."""
    raw = os.environ.get(env_var, "").strip()
    if not raw:
        return None
    try:
        value = int(raw)
    except ValueError:
        _logger.warning("%s is not an integer (%r); ignoring it", env_var, raw)
        return None
    if value <= 0:
        _logger.warning("%s must be positive (%r); ignoring it", env_var, raw)
        return None
    return value


def _resolve_os_env() -> OSEnvSpec:
    """Decode the supplied policy without downgrading malformed configuration."""
    return resolve_harness_os_env(_ENV_OS_ENV)


def _resolve_base_url() -> str | None:
    """The gateway API root, validated so a broken value fails loudly."""
    raw = os.environ.get(_ENV_BASE_URL, "").strip()
    if not raw:
        return None
    from omnigent.onboarding.deepseek_gateway import validate_deepseek_base_url

    return validate_deepseek_base_url(raw)


def _build_deepseek_executor() -> Executor:
    """Construct the inner executor from the spawn environment."""
    os_env = _resolve_os_env()
    reject_unsupported_harness_sandbox(os_env, "DeepSeek")
    base_url = _resolve_base_url()
    model = os.environ.get(_ENV_MODEL) or None
    route = resolve_route(
        model=model,
        base_url=base_url,
        api_key=os.environ.get(_ENV_API_KEY) or None,
        wire_api=os.environ.get(_ENV_WIRE_API) or None,
        context_window=_parse_positive_int(_ENV_CONTEXT_WINDOW),
        max_tokens=_parse_positive_int(_ENV_MAX_TOKENS),
    )
    return DeepSeekExecutor(
        dsh_path=resolve_harness_path("deepseek"),
        cwd=os.environ.get(_ENV_CWD) or os.environ.get("OMNIGENT_RUNNER_WORKSPACE"),
        model=model,
        route=route,
        omnigent_mcp=_parse_truthy(_ENV_OMNIGENT_MCP, default=True),
        os_env=os_env,
    )


def create_app() -> FastAPI:
    """
    Build the DeepSeek harness's FastAPI app.

    Required entry point per the harness contract — the runner imports this
    module and invokes ``create_app()`` to get the app it serves. The wrapped
    :class:`DeepSeekExecutor` is constructed lazily on the first turn, so an
    absent ``dsh`` CLI surfaces as a request-time error rather than an app-boot
    crash.
    """
    adapter = ExecutorAdapter(
        executor_factory=_build_deepseek_executor,
        harness_label="DeepSeek Harness",
    )
    return adapter.build()

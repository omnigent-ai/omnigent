"""
``harness: copilot`` wrap.

Thin module exposing :func:`create_app` — the entrypoint the shared
:mod:`omnigent.runtime.harnesses._runner` invokes after the parent process
resolves ``"copilot"`` to this module via
:data:`omnigent.runtime.harnesses._HARNESS_MODULES`.

Wraps a :class:`omnigent.inner.copilot_executor.CopilotExecutor`, which drives
a persistent GitHub Copilot SDK (``github-copilot-sdk``) session. Mirrors the
cursor / antigravity wraps' env-var config flow.

By default the session talks to GitHub's Copilot backend, authenticated by a
GitHub token. When the workflow layer sets ``HARNESS_COPILOT_GATEWAY``, the
session instead uses the SDK's bring-your-own-provider mode against the
Databricks Unity Gateway and no GitHub token is used.

Env vars read at startup:

- ``HARNESS_COPILOT_MODEL``: Copilot model id, e.g. ``"claude-haiku-4.5"`` or
  ``"gpt-5-mini"``. ``None`` lets Copilot auto-select. Without the gateway, a
  ``databricks-*`` id (from a spec authored for another harness) is dropped by
  the executor; with it, the id names the gateway endpoint.
- ``HARNESS_COPILOT_CWD``: working directory the session operates in.
  ``None`` falls back to ``os_env.cwd`` then the process cwd.
- ``HARNESS_COPILOT_GITHUB_TOKEN``: GitHub token carrying Copilot access, used
  as the SDK ``github_token``. ``None`` falls back to an inherited
  ``COPILOT_GITHUB_TOKEN`` / ``GH_TOKEN`` / ``GITHUB_TOKEN``, then the ``gh``
  CLI's stored login.
- ``HARNESS_COPILOT_GITHUB_HOST``: GitHub Enterprise hostname (e.g.
  ``"acme.ghe.com"``) to authenticate against. ``None`` falls back to the
  configured ``copilot.github_host``, then Copilot's default ``github.com``.
- ``HARNESS_COPILOT_OS_ENV``: JSON-encoded :class:`OSEnvSpec` (its ``cwd`` is
  used when ``HARNESS_COPILOT_CWD`` is unset). Defaults to
  ``caller_process + sandbox=none``.
- ``HARNESS_COPILOT_SKILLS_FILTER``: JSON ``str | list[str]`` (parity;
  copilot has no skill mechanism wired here). Defaults to ``"all"``.
- ``HARNESS_COPILOT_BUNDLE_DIR`` / ``HARNESS_COPILOT_AGENT_NAME``:
  reserved for future use.
- ``HARNESS_COPILOT_GATEWAY``: ``"true"`` routes the session through the
  Databricks Unity Gateway.
- ``HARNESS_COPILOT_DATABRICKS_PROFILE``: Databricks config profile whose
  workspace and credentials the gateway uses. ``None`` uses the default chain.
  The harness derives the gateway URLs from the workspace host and mints the
  bearer with the ``databricks auth token`` helper.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from fastapi import FastAPI

from omnigent.inner.copilot_executor import CopilotExecutor, CopilotGatewayConfig
from omnigent.inner.datamodel import OSEnvSpec
from omnigent.inner.executor import Executor
from omnigent.inner.os_env_serialization import resolve_harness_os_env
from omnigent.runtime.harnesses._executor_adapter import ExecutorAdapter

_logger = logging.getLogger(__name__)

_ENV_MODEL = "HARNESS_COPILOT_MODEL"
_ENV_CWD = "HARNESS_COPILOT_CWD"
_ENV_GITHUB_TOKEN = "HARNESS_COPILOT_GITHUB_TOKEN"
_ENV_GITHUB_HOST = "HARNESS_COPILOT_GITHUB_HOST"
_ENV_OS_ENV = "HARNESS_COPILOT_OS_ENV"
_ENV_SKILLS_FILTER = "HARNESS_COPILOT_SKILLS_FILTER"
_ENV_BUNDLE_DIR = "HARNESS_COPILOT_BUNDLE_DIR"
_ENV_AGENT_NAME = "HARNESS_COPILOT_AGENT_NAME"
_ENV_GATEWAY = "HARNESS_COPILOT_GATEWAY"
_ENV_GATEWAY_PROFILE = "HARNESS_COPILOT_DATABRICKS_PROFILE"


def _resolve_os_env() -> OSEnvSpec:
    """Decode the supplied policy without downgrading malformed configuration."""
    return resolve_harness_os_env(_ENV_OS_ENV)


def _resolve_skills_filter() -> str | list[str]:
    """Resolve ``skills_filter`` from :data:`_ENV_SKILLS_FILTER` (defaults ``"all"``)."""
    raw = os.environ.get(_ENV_SKILLS_FILTER, "").strip()
    if not raw:
        return "all"
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError as exc:
        _logger.warning(
            "%s is not valid JSON (%s); falling back to 'all'", _ENV_SKILLS_FILTER, exc
        )
        return "all"
    if isinstance(decoded, str) and decoded in ("all", "none"):
        return decoded
    if isinstance(decoded, list) and all(isinstance(s, str) for s in decoded):
        return decoded
    _logger.warning(
        "%s decoded to unsupported shape %r; falling back to 'all'", _ENV_SKILLS_FILTER, decoded
    )
    return "all"


def _env_value(name: str) -> str | None:
    return os.environ.get(name, "").strip() or None


def _resolve_gateway_config() -> CopilotGatewayConfig | None:
    """Return the Databricks gateway transport from env, or ``None`` for GitHub.

    :raises RuntimeError: If the gateway is requested but no workspace host
        can be resolved for the profile, or the Databricks config file cannot
        be parsed (reported without the parser's text, which may hold credentials).
    """
    if (_env_value(_ENV_GATEWAY) or "").lower() not in ("1", "true", "yes"):
        return None
    from omnigent.inner.databricks_executor import (
        _databricks_gateway_host,
        databricks_bearer_token_command,
    )

    profile = _env_value(_ENV_GATEWAY_PROFILE)
    config_unreadable = False
    host: str | None = None
    try:
        host = _databricks_gateway_host(profile)
    except Exception:  # noqa: BLE001 - parser errors can embed raw config lines (credentials).
        config_unreadable = True
    if config_unreadable:
        # Raised outside the handler so neither the original text nor a chained
        # exception can reach session output.
        raise RuntimeError(
            "Copilot is configured for the Databricks gateway, but the Databricks config "
            "file could not be read; check its syntax (run `databricks auth profiles`) and retry"
        )
    if not host:
        target = f"profile {profile!r}" if profile else "the default Databricks profile"
        raise RuntimeError(
            f"Copilot is configured for the Databricks gateway, but {target} has no "
            "workspace host; run `databricks auth login` and retry"
        )
    host = host.rstrip("/")
    return CopilotGatewayConfig(
        host=host, auth_command=databricks_bearer_token_command(host, profile)
    )


def _build_copilot_executor() -> Executor:
    """Construct a :class:`CopilotExecutor` from env-var config.

    Called lazily by the :class:`ExecutorAdapter` on the first turn, so a
    missing ``github-copilot-sdk`` install surfaces as a request-time error
    rather than an app-boot crash.

    :raises ImportError: If the ``github-copilot-sdk`` package isn't installed.
    """
    bundle_dir_raw = os.environ.get(_ENV_BUNDLE_DIR, "").strip()
    bundle_dir = Path(bundle_dir_raw) if bundle_dir_raw else None
    return CopilotExecutor(
        cwd=os.environ.get(_ENV_CWD) or None,
        os_env=_resolve_os_env(),
        model=os.environ.get(_ENV_MODEL) or None,
        github_token=os.environ.get(_ENV_GITHUB_TOKEN) or None,
        github_host=os.environ.get(_ENV_GITHUB_HOST) or None,
        bundle_dir=bundle_dir,
        agent_name=os.environ.get(_ENV_AGENT_NAME, "").strip() or None,
        skills_filter=_resolve_skills_filter(),
        gateway=_resolve_gateway_config(),
    )


def create_app() -> FastAPI:
    """Build the copilot harness's FastAPI app (required entry point)."""
    adapter = ExecutorAdapter(executor_factory=_build_copilot_executor, harness_label="Copilot")
    return adapter.build()

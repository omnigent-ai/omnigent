"""
``harness: copilot`` wrap.

Thin module exposing :func:`create_app` — the entrypoint the shared
:mod:`omnigent.runtime.harnesses._runner` invokes after the parent process
resolves ``"copilot"`` to this module via
:data:`omnigent.runtime.harnesses._HARNESS_MODULES`.

Wraps a :class:`omnigent.inner.copilot_executor.CopilotExecutor`, which drives
a persistent Microsoft Copilot SDK (``microsoft-copilot-sdk``) session. Mirrors the
cursor / antigravity wraps' env-var config flow.

By default the session talks to GitHub's Copilot backend, authenticated by a
GitHub token. When the workflow layer sets ``HARNESS_COPILOT_GATEWAY``, the
session instead uses the SDK's bring-your-own-provider mode against the
Databricks Unity Gateway and no GitHub token is used. When it sets
``HARNESS_COPILOT_PROVIDER_BASE_URL``, the session uses that Anthropic- or
OpenAI-compatible endpoint the same way.

Env vars read at startup:

- ``HARNESS_COPILOT_MODEL``: Copilot model id, e.g. ``"claude-haiku-4.5"`` or
  ``"gpt-5-mini"``. ``None`` lets Copilot auto-select. Without the gateway, a
  ``databricks-*`` id (from a spec authored for another harness) is dropped by
  the executor; with it, the id names the gateway endpoint.
- ``HARNESS_COPILOT_CWD``: working directory the session operates in.
  ``None`` falls back to ``os_env.cwd`` then the process cwd.
- ``HARNESS_COPILOT_GITHUB_TOKEN``: GitHub token carrying Copilot access, used
  as the SDK ``github.token``. ``None`` falls back to an inherited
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
- ``HARNESS_COPILOT_PROVIDER_BASE_URL``: an Anthropic- or OpenAI-compatible
  endpoint to route the session through.
- ``HARNESS_COPILOT_PROVIDER_TYPE``: ``"anthropic"`` or ``"openai"``.
- ``HARNESS_COPILOT_PROVIDER_AUTH_COMMAND``: shell command that prints the
  endpoint's bearer token.
- ``HARNESS_COPILOT_PROVIDER_WIRE_API``: ``"completions"`` or ``"responses"``
  for an ``openai`` endpoint; unset uses the SDK default.
"""

from __future__ import annotations

import json
import logging
import os
from pathlib import Path

from fastapi import FastAPI

from omnigent.inner.copilot_executor import (
    CopilotByokProviderConfig,
    CopilotEntraConfig,
    CopilotExecutor,
    CopilotGatewayConfig,
    CopilotProviderConfig,
)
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
_ENV_PROVIDER_BASE_URL = "HARNESS_COPILOT_PROVIDER_BASE_URL"
_ENV_PROVIDER_TYPE = "HARNESS_COPILOT_PROVIDER_TYPE"
_ENV_PROVIDER_AUTH_COMMAND = "HARNESS_COPILOT_PROVIDER_AUTH_COMMAND"
_ENV_PROVIDER_WIRE_API = "HARNESS_COPILOT_PROVIDER_WIRE_API"
_ENV_MCP_SERVERS = "HARNESS_COPILOT_MCP_SERVERS"
_ENV_SKILL_DIRECTORIES = "HARNESS_COPILOT_SKILL_DIRECTORIES"
_ENV_CUSTOM_AGENTS = "HARNESS_COPILOT_CUSTOM_AGENTS"
_ENV_SELECTED_AGENT = "HARNESS_COPILOT_SELECTED_AGENT"
_ENV_RESUME_SESSION_ID = "HARNESS_COPILOT_RESUME_SESSION_ID"
_ENV_BYOK_PROVIDER = "HARNESS_COPILOT_BYOK_PROVIDER"
_ENV_ENTRA_CLIENT_ID = "HARNESS_COPILOT_ENTRA_CLIENT_ID"
_ENV_ENTRA_MATS_APP_NAME = "HARNESS_COPILOT_ENTRA_MATS_APP_NAME"
_ENV_ENTRA_ONE_AUTH_APP_ID = "HARNESS_COPILOT_ENTRA_ONE_AUTH_APP_ID"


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


def _resolve_provider_config() -> CopilotProviderConfig | None:
    """Return the compatible-endpoint transport from env, or ``None``.

    :raises RuntimeError: If the endpoint is set without a supported type or
        a token command.
    """
    base_url = _env_value(_ENV_PROVIDER_BASE_URL)
    if base_url is None:
        return None
    provider_type = _env_value(_ENV_PROVIDER_TYPE)
    auth_command = _env_value(_ENV_PROVIDER_AUTH_COMMAND)
    if provider_type not in ("anthropic", "openai") or auth_command is None:
        raise RuntimeError(
            "Copilot is configured for a model provider, but its type or credential is "
            "missing; check the provider in ~/.omnigent/config.yaml and retry"
        )
    return CopilotProviderConfig(
        type=provider_type,
        base_url=base_url,
        auth_command=auth_command,
        wire_api=_env_value(_ENV_PROVIDER_WIRE_API),
    )


def _resolve_json_env(name: str, expected_type: type) -> object | None:
    """Decode an optional JSON env var, warning and returning ``None`` if invalid."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return None
    try:
        decoded = json.loads(raw)
    except json.JSONDecodeError as exc:
        _logger.warning("%s is not valid JSON (%s); ignoring", name, exc)
        return None
    if not isinstance(decoded, expected_type):
        _logger.warning("%s must decode to %s; ignoring", name, expected_type.__name__)
        return None
    return decoded


def _resolve_byok_provider_config() -> CopilotByokProviderConfig | None:
    """Decode optional generic BYOK provider config from env."""
    decoded = _resolve_json_env(_ENV_BYOK_PROVIDER, dict)
    if not isinstance(decoded, dict):
        return None
    name = decoded.get("name")
    ptype = decoded.get("type")
    base_url = decoded.get("base_url")
    if (
        not isinstance(name, str)
        or not name
        or ptype not in ("openai", "anthropic", "azure", "google")
        or not isinstance(base_url, str)
        or not base_url
    ):
        _logger.warning("%s missing required name/type/base_url; ignoring", _ENV_BYOK_PROVIDER)
        return None
    wire_api = decoded.get("wire_api")
    if wire_api not in (None, "completions", "responses"):
        wire_api = None
    azure = decoded.get("azure") if isinstance(decoded.get("azure"), dict) else None
    headers = (
        {str(k): str(v) for k, v in decoded["headers"].items()}
        if isinstance(decoded.get("headers"), dict)
        else None
    )
    return CopilotByokProviderConfig(
        name=name,
        type=ptype,
        base_url=base_url,
        api_key=decoded.get("api_key") if isinstance(decoded.get("api_key"), str) else None,
        bearer_token=(
            decoded.get("bearer_token") if isinstance(decoded.get("bearer_token"), str) else None
        ),
        wire_api=wire_api,
        azure=azure,
        headers=headers,
    )


def _resolve_entra_config() -> CopilotEntraConfig | None:
    """Decode optional Entra ID / Foundry auth config from env."""
    client_id = _env_value(_ENV_ENTRA_CLIENT_ID)
    if not client_id:
        return None
    return CopilotEntraConfig(
        client_id=client_id,
        mats_app_name=_env_value(_ENV_ENTRA_MATS_APP_NAME),
        one_auth_application_id=_env_value(_ENV_ENTRA_ONE_AUTH_APP_ID),
    )


def _build_copilot_executor() -> Executor:
    """Construct a :class:`CopilotExecutor` from env-var config.

    Called lazily by the :class:`ExecutorAdapter` on the first turn, so a
    missing ``microsoft-copilot-sdk`` install surfaces as a request-time error
    rather than an app-boot crash.

    :raises ImportError: If the ``microsoft-copilot-sdk`` package isn't installed.
    """
    bundle_dir_raw = os.environ.get(_ENV_BUNDLE_DIR, "").strip()
    bundle_dir = Path(bundle_dir_raw) if bundle_dir_raw else None
    mcp_servers_raw = _resolve_json_env(_ENV_MCP_SERVERS, dict)
    mcp_servers = mcp_servers_raw if isinstance(mcp_servers_raw, dict) else None
    skill_dirs_raw = _resolve_json_env(_ENV_SKILL_DIRECTORIES, list)
    skill_dirs = (
        [s for s in skill_dirs_raw if isinstance(s, str) and s.strip()]
        if isinstance(skill_dirs_raw, list)
        else None
    )
    custom_agents_raw = _resolve_json_env(_ENV_CUSTOM_AGENTS, list)
    custom_agents = (
        [a for a in custom_agents_raw if isinstance(a, dict)]
        if isinstance(custom_agents_raw, list)
        else None
    )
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
        provider=_resolve_provider_config(),
        byok_provider=_resolve_byok_provider_config(),
        entra=_resolve_entra_config(),
        mcp_servers=mcp_servers,
        skill_directories=skill_dirs,
        custom_agents=custom_agents,
        selected_agent=_env_value(_ENV_SELECTED_AGENT),
        resume_session_id=_env_value(_ENV_RESUME_SESSION_ID),
    )


def create_app() -> FastAPI:
    """Build the copilot harness's FastAPI app (required entry point)."""
    adapter = ExecutorAdapter(executor_factory=_build_copilot_executor, harness_label="Copilot")
    return adapter.build()

"""CLI entry point for omnigent."""

from __future__ import annotations

import base64
import concurrent.futures
import contextlib
import contextvars
import copy
import errno
import functools
import hashlib
import json
import logging
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import asdict, dataclass, replace
from importlib import import_module, resources
from pathlib import Path
from typing import (
    TYPE_CHECKING,
    Any,
    BinaryIO,
    Literal,
    NoReturn,
    TextIO,
    TypeAlias,
    cast,
    get_args,
)

import click
import psutil
import yaml
from pydantic import BaseModel, ConfigDict
from rich import box
from rich.console import Console
from rich.table import Table

from omnigent._platform import IS_WINDOWS, resolve_repo_symlink
from omnigent._startup_events import capture_cli_entry, record_startup_event
from omnigent.cli_common import (
    RESUME_PICKER_SENTINEL as _RESUME_PICKER_SENTINEL,
)

# Interactive harness/credential configuration lives in omnigent.cli_config; the
# config/setup Click commands and the first-run plan call these entry points.
from omnigent.cli_config import (
    _adopt_ambient_credentials,
    _credential_label,
    _isolated_databricks_cfg,
    _print_credentials_by_harness,
    _repair_invalid_provider_entries,
    _run_configure_databricks,
    _run_configure_harnesses_interactive,
    _warn_missing_harness_dependencies,
)
from omnigent.cli_diagnostics import printable as _printable
from omnigent.cli_invocation import WRAPPER_COMMAND_ENV, cli_invocation
from omnigent.cli_native import register_native_commands as _register_native_commands
from omnigent.cli_sandbox import lakebox as _lakebox_alias_group
from omnigent.cli_sandbox import sandbox as _sandbox_group
from omnigent.config import (
    _ignored_project_harness_keys,
    _merge_effective_config,
    global_config_path,
    load_global_config,
    load_local_config,
    resolve_effective_config,
)
from omnigent.configuration_commands import cloud as _configuration_cloud
from omnigent.harness_aliases import canonicalize_harness
from omnigent.host.daemon_lifecycle import (
    DAEMON_CONFIG_SIG_ENV_VAR,
    WORKSPACE_DISCOVERY_BUDGET_S,
)
from omnigent.host.daemon_lifecycle import (
    HostDaemonRecord as _HostDaemonRecord,
)
from omnigent.host.daemon_lifecycle import (
    daemon_record_path as _daemon_record_path_for,
)
from omnigent.host.daemon_lifecycle import (
    daemon_registry_dir as _daemon_registry_dir_for,
)
from omnigent.host.daemon_lifecycle import (
    daemon_target_server_url as _daemon_target_server_url,
)
from omnigent.host.daemon_lifecycle import (
    find_same_workspace_daemon as _find_same_workspace_daemon,
)
from omnigent.host.daemon_lifecycle import (
    normalize_daemon_target as _normalize_daemon_target_impl,
)
from omnigent.host.daemon_lifecycle import (
    record_flock_is_held as _record_flock_is_held,
)
from omnigent.host.daemon_lifecycle import write_daemon_record as _write_daemon_record_impl
from omnigent.host.local_server import (
    _DEFAULT_LOCAL_PORT,
    LocalServerStartupError,
    _pid_alive,
    _read_local_server_base_path,
    _read_local_server_frame_ancestors,
    consume_failed_server_log_tail,
    ensure_local_omnigent_server,
    local_server_status,
    local_server_still_serves,
    local_server_url_if_healthy,
    local_url_has_foreign_listener,
    server_config_signature,
    stop_local_omnigent_server,
    stop_untracked_local_server,
)
from omnigent.inner import _proc, ui
from omnigent.integration_daemon import IntegrationDaemon
from omnigent.onboarding.sandboxes import available_providers as _sandbox_providers
from omnigent.process_logging import (
    LOG_LEVEL_ENV_VAR,
    LOG_TO_STDERR_ENV_VAR,
    data_dir,
    ensure_stdio_survives_unencodable_output,
    env_truthy,
    process_log_dir_reference,
)
from omnigent.util.json_types import JsonObject as _JsonObject
from omnigent.util.server_url import ServerUrl, format_host_port
from omnigent.util.server_url import org_id_from_url as _org_id_from_url
from omnigent.util.uuid import normalize_uuid

if TYPE_CHECKING:
    import httpx
    from packaging.version import Version

    from omnigent.db.utils import SchemaOptions, SchemaPolicy
    from omnigent.host.daemon_lifecycle import DaemonLifecycleLock
    from omnigent.inner.databricks_executor import _DatabricksBearerAuth
    from omnigent.install_ledger import InstallLedger
    from omnigent.onboarding.acp_auth import AcpAgentEntry
    from omnigent.server.smart_routing import LLMRoutingClient
    from omnigent.server_rejection import ServerRejection
    from omnigent.smart_routing_cli import ArmedSession
    from omnigent.spec.types import LLMConfig
    from omnigent.update_check import _InstalledWheelInfo


# Any: YAML configs have heterogeneous value types (str, int, list, etc.)
def _load_config(path: str | None) -> dict[str, Any]:  # type: ignore[explicit-any]
    """
    Load and return config from a YAML file.
    Returns an empty dict if no path is provided.
    """
    if path is None:
        return {}
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


def _resolve_server_configuration(
    config_path: str | None,
    database_uri: str | None,
    conversation_database_uri: str | None,
    artifact_location: str | None,
) -> dict[str, Any]:
    """Resolve file settings and storage locations once for startup."""
    from omnigent.server.server_config import (
        SESSION_TITLE_INSTRUCTIONS_KEY,
        load_server_config,
    )

    cfg = _load_config(config_path)
    authority_id = cfg.get("shared_preferences_authority_id")
    if authority_id is not None:
        from pydantic import TypeAdapter, ValidationError

        from omnigent.preference_sync import Name

        try:
            authority_id = TypeAdapter(Name).validate_python(authority_id)
        except ValidationError:
            raise click.ClickException(
                "Invalid shared_preferences_authority_id: expected a nonempty string "
                "of at most 128 characters without surrounding whitespace."
            ) from None
    server_config: dict[str, Any] | None = cfg
    if config_path is None:
        # Without -c, create_app gets the resolved server config (OMNIGENT_CONFIG
        # or <data_dir>/config.yaml); the user config only fills in
        # session_title_instructions when the server config leaves it unset.
        resolved_server_config = dict(load_server_config())
        title_instructions = _load_global_config().get(SESSION_TITLE_INSTRUCTIONS_KEY)
        if title_instructions is not None:
            resolved_server_config.setdefault(SESSION_TITLE_INSTRUCTIONS_KEY, title_instructions)
        # Pass the dict even when empty so create_app doesn't re-read the file.
        server_config = resolved_server_config

    # Let the server-config reader (branding) see the same ``-c`` file.
    if config_path:
        os.environ["OMNIGENT_CONFIG"] = str(Path(config_path).resolve())

    # CLI args take precedence over config file, which takes precedence
    # over defaults.
    db_uri = database_uri or cfg.get("database_uri", _default_db_uri())
    conv_db_uri = conversation_database_uri or cfg.get("conversation_database_uri", None)
    art_loc = artifact_location or cfg.get("artifact_location", _default_artifact_location())

    # Resolve relative artifact location against config file's directory
    # (only when the value came from the config file, not CLI).
    if config_path and artifact_location is None and not Path(art_loc).is_absolute():
        art_loc = str(Path(config_path).parent / art_loc)

    return {
        "config_path": config_path,
        "cfg": cfg,
        "server_config": server_config,
        "database_uri": db_uri,
        "authority_id": authority_id,
        "conversation_database_uri": conv_db_uri,
        "artifact_location": art_loc,
    }


def _parse_model_prefixes(
    raw: object,
) -> list[str] | None:
    """Normalize the ``model_prefix`` config into a list of prefixes.

    Accepts a single string (``"databricks-"``) or a list
    (``["databricks-", "system.ai."]``); blanks are dropped.

    :returns: The configured prefixes — an explicit empty list is honoured as
        "this catalog carries no prefix" — or ``None`` when the key is absent or
        malformed, leaving :data:`MODEL_ID_PREFIXES` in place.
    """
    if raw is None:
        return None
    if isinstance(raw, str):
        raw = [raw]
    if not isinstance(raw, list):
        return None
    return [p.strip() for p in raw if isinstance(p, str) and p.strip()]


def _parse_native_hook_allow_cache_seconds(raw: object) -> Callable[[], float] | None:
    """Parse the ``native_hook_allow_cache_seconds`` server config value.

    :param raw: The configured window in seconds, e.g. ``60``; ``None`` when
        the key is absent.
    :returns: A resolver for ``RuntimeCaps.native_hook_allow_cache_seconds``,
        or ``None`` to keep every native policy hook a server round trip.
    :raises click.ClickException: If the value is not a number.
    """
    if raw is None:
        return None
    if isinstance(raw, bool) or not isinstance(raw, (int, float)):
        raise click.ClickException("native_hook_allow_cache_seconds must be a number of seconds")
    seconds = float(raw)
    return lambda: seconds


def _routing_config_text(routing_cfg: Mapping[str, object], key: str) -> str:
    value = routing_cfg.get(key)
    if isinstance(value, str):
        return value.strip()
    if not value:
        return ""
    raise click.ClickException(f"routing.{key} must be a string")


def parse_routing_settings(
    routing_cfg: Any,  # type: ignore[explicit-any]  # parsed YAML block
) -> Any:  # type: ignore[explicit-any]  # RoutingSettings
    """Parse the ``routing:`` block into the shared ``RoutingSettings``.

    This is the only place ``routing.*`` config is read; every consumer
    (the routing clients, the subagent router) reads the dataclass off
    ``RuntimeCaps`` instead.

    :param routing_cfg: The parsed ``routing:`` mapping, or ``None``.
    :returns: A :class:`~omnigent.server.smart_routing.RoutingSettings`;
        all-defaults when the block is absent or malformed.
    """
    from omnigent.server.smart_routing import (
        DEFAULT_ROUTER_NAME,
        MODEL_ID_PREFIXES,
        RoutingSettings,
        parse_routing_tables,
    )

    if not isinstance(routing_cfg, dict):
        return RoutingSettings()
    router_name = (routing_cfg.get("router_name") or "").strip() or DEFAULT_ROUTER_NAME
    selection_model = (routing_cfg.get("selection_model") or "").strip() or None
    prefixes = _parse_model_prefixes(routing_cfg.get("model_prefix"))
    return RoutingSettings(
        router_name=router_name,
        selection_model=selection_model,
        # Only an absent key falls back: ``model_prefix: []`` means bare ids.
        model_prefixes=MODEL_ID_PREFIXES if prefixes is None else tuple(prefixes),
        # The arm menu / alias / effort tables a deployment fronting a different
        # catalog overrides; absent keys keep the built-in defaults.
        **parse_routing_tables(routing_cfg),
    )


# Databricks workspaces serve the routing API under this path.
_AIGW_ROUTING_PATH = "/ai-gateway/routing/v1"


def _databricks_provider_profile(
    cfg: Any,  # type: ignore[explicit-any]  # parsed server config
) -> str | None:
    """Return the profile of the config's Databricks provider, if any.

    Reads the server ``--config`` first and falls back to the global
    ``providers:`` block, which is where most deployments declare their
    workspace. A ``default:``-flagged entry wins so a workspace that also
    declares a secondary Databricks provider still routes against the primary.

    :param cfg: The parsed server ``--config`` mapping.
    :returns: The Databricks profile name, or ``None`` when the deployment
        declares no ``kind: databricks`` provider.
    """
    providers = cfg.get("providers") if isinstance(cfg, dict) else None
    if not isinstance(providers, dict):
        from omnigent.onboarding.provider_config import load_config as load_provider_config

        providers = load_provider_config().get("providers")
    if not isinstance(providers, dict):
        return None
    matches: list[tuple[bool, str]] = []
    for entry in providers.values():
        if not isinstance(entry, dict) or entry.get("kind") != "databricks":
            continue
        profile = entry.get("profile")
        if isinstance(profile, str) and profile.strip():
            matches.append((bool(entry.get("default")), profile.strip()))
    if not matches:
        return None
    matches.sort(key=lambda m: not m[0])
    return matches[0][1]


def _build_default_databricks_routing_client(
    cfg: Any,  # type: ignore[explicit-any]  # parsed server config
    settings: Any,  # type: ignore[explicit-any]  # RoutingSettings
) -> Any | None:  # type: ignore[explicit-any]  # ExternalRoutingClient | None
    """Route through the workspace's Unity Gateway when no ``routing:`` block exists.

    A Databricks-backed deployment gets smart routing without extra
    config: the client points at that workspace's routing API and authenticates
    with the same profile. Returns ``None`` for any other deployment, so the
    built-in judge stays the fallback.

    :param cfg: The parsed server ``--config`` mapping.
    :param settings: The parsed routing settings (all defaults here).
    :returns: A configured client, or ``None`` when there is no Databricks
        provider or its workspace host can't be resolved.
    """
    profile = _databricks_provider_profile(cfg)
    if profile is None:
        return None
    from omnigent.runtime.credentials.databricks import resolve_databricks_workspace

    try:
        host = resolve_databricks_workspace(profile).host.rstrip("/")
    except Exception:  # noqa: BLE001 — unresolvable workspace just means no routing
        logging.getLogger(__name__).info(
            "routing: could not resolve workspace host for Databricks profile %r; "
            "leaving smart routing off",
            profile,
        )
        return None
    if not host:
        return None
    from omnigent.server.smart_routing import ExternalRoutingClient

    return ExternalRoutingClient(
        base_url=host + _AIGW_ROUTING_PATH,
        router_name=settings.router_name,
        databricks_profile=profile,
        model_prefixes=list(settings.model_prefixes),
        selection_model=settings.selection_model,
        menus=settings.menus,
        servable_aliases=settings.servable_aliases,
    )


def _build_external_routing_client(
    routing_cfg: Any,  # type: ignore[explicit-any]  # parsed YAML block
    settings: Any = None,  # type: ignore[explicit-any]  # RoutingSettings | None
    cfg: Any = None,  # type: ignore[explicit-any]  # parsed server config
) -> Any | None:  # type: ignore[explicit-any]  # ExternalRoutingClient | None
    """Build an :class:`ExternalRoutingClient` from the ``routing:`` config.

    Requires ``base_url`` + ``router_name``. Auth mirrors the ``llm:`` block:
    an explicit, provider-agnostic ``api_key`` (``${ENV}`` expanded) wins,
    else the Databricks ``profile`` convenience, else the deployment's own
    ``kind: databricks`` provider profile, else unauthenticated.
    Optional ``model_prefix`` (a single prefix or a list of prefixes) is
    stripped from catalog model ids sent to the router (and restored on its
    answer) — e.g. ``"databricks-"`` when serving-endpoint names carry that
    prefix but the router keys on bare ids, or ``"system.ai."`` for Unity
    Catalog foundation-model ids.

    :param routing_cfg: The parsed ``routing:`` mapping (a dict with
        ``provider == "external"``, per the caller).
    :param settings: The parsed routing settings, supplying the extraction
        model, scenario menus, and model prefixes. ``None`` parses them from
        *routing_cfg*.
    :param cfg: The parsed server ``--config`` mapping, read only for the
        provider profile fallback. ``None`` skips that fallback.
    :returns: A configured client, or ``None`` when required config is
        missing (a warning is logged; routing stays off rather than raising).
    """
    if settings is None:
        settings = parse_routing_settings(routing_cfg)
    base_url = _routing_config_text(routing_cfg, "base_url")
    router_name = _routing_config_text(routing_cfg, "router_name")
    api_key = _routing_config_text(routing_cfg, "api_key")
    profile = _routing_config_text(routing_cfg, "profile")

    if not base_url or not router_name:
        click.echo(
            "routing.provider=external requires base_url and router_name; skipping",
            err=True,
        )
        return None

    from omnigent.server.smart_routing import _bearer_auth

    # Auth precedence mirrors the ``llm:`` block: an explicit (provider-
    # agnostic) api_key wins (static bearer), else the Databricks ``profile``
    # is passed through so the client mints a fresh bearer per call (OAuth
    # refresh — a token captured once here would 401 after ~1h), else
    # unauthenticated.
    auth = None
    databricks_profile: str | None = None
    if api_key:
        from omnigent.spec import expand_env_vars

        auth = _bearer_auth(expand_env_vars({"api_key": api_key})["api_key"])
    elif profile:
        databricks_profile = profile
    else:
        # Named nowhere in ``routing:``, but the deployment's own Databricks
        # provider names one. Take it rather than falling through to the
        # ambient SDK chain: ambient resolves by host or [DEFAULT], and a
        # workspace with two profiles on one host then has the router
        # authenticating as a different identity than the panes it routes.
        databricks_profile = _databricks_provider_profile(cfg) if cfg is not None else None

    from omnigent.server.smart_routing import ExternalRoutingClient

    return ExternalRoutingClient(
        base_url=base_url,
        router_name=router_name,
        auth=auth,
        databricks_profile=databricks_profile,
        model_prefixes=list(settings.model_prefixes),
        selection_model=settings.selection_model,
        menus=settings.menus,
        servable_aliases=settings.servable_aliases,
    )


def _build_local_llm_routing_client(
    server_llm: LLMConfig | None,
) -> LLMRoutingClient | None:
    """Build the built-in :class:`LLMRoutingClient` from the ``llm:`` block.

    :param server_llm: The parsed server-level ``LLMConfig``.
    :returns: A configured client, or ``None`` when there is no ``llm:``
        block (or its policy client can't be built).
    """
    if server_llm is None:
        return None
    from omnigent.runtime.policies.builder import (
        _build_policy_llm_client,
        _resolve_server_llm_connection,
    )

    conn = _resolve_server_llm_connection(server_llm)
    policy_client = _build_policy_llm_client(server_llm, conn)
    if policy_client is None:
        return None
    from omnigent.server.smart_routing import LLMRoutingClient

    return LLMRoutingClient(policy_client)


def _build_routing_backends(
    cfg: Any,  # type: ignore[explicit-any]  # parsed server config
    server_llm: Any,  # type: ignore[explicit-any]  # LLMConfig | None
    settings: Any,  # type: ignore[explicit-any]  # RoutingSettings
) -> Any:  # type: ignore[explicit-any]  # RoutingBackends
    """Build BOTH routing backends from configuration alone — no opt-in env needed.

    They are not alternatives. The external client's picks are Unity Gateway catalog
    ids, so a harness whose inference runs off something else is served by the
    built-in judge instead (see :mod:`omnigent.server.routing_backend`).

    An explicit ``routing:`` block chooses the external side by ``provider``:

    * ``external`` — call an external ``routes:select`` service.
    * ``none`` — opt out of routing entirely; neither backend.
    * anything else — no external side, the built-in judge only.

    With no ``routing:`` block at all, a Databricks-backed deployment gets its
    own workspace Unity Gateway as the external side. Managed deployments override
    ``RuntimeCaps.routing_backends`` themselves.

    :param cfg: The parsed server ``--config`` mapping.
    :param server_llm: The parsed server-level ``LLMConfig``, or ``None``.
    :param settings: The parsed routing settings.
    :returns: The pair; both sides may be ``None`` (routing off).
    """
    from omnigent.server.routing_backend import RoutingBackends

    routing_cfg = cfg.get("routing")
    provider = routing_cfg.get("provider") if isinstance(routing_cfg, dict) else None
    if provider == "none":
        return RoutingBackends()
    external: Any = None  # type: ignore[explicit-any]
    if provider == "external":
        external = _build_external_routing_client(routing_cfg, settings, cfg)
    elif not isinstance(routing_cfg, dict):
        external = _build_default_databricks_routing_client(cfg, settings)
    return RoutingBackends(external=external, local=_build_local_llm_routing_client(server_llm))


def _server_uvicorn_log_config(
    log_path: Path | None = None,
    *,
    log_to_stderr: bool | None = None,
) -> dict[str, object]:
    """
    Return Uvicorn logging config with request-duration access logs.

    Uvicorn emits the FastAPI access line itself, so Omnigent standardizes
    its default and access formatters while preserving handler routing and
    request-duration enrichment.

    :param log_path: Optional server process log file. When set, Uvicorn
        default/error/access logs write there.
    :param log_to_stderr: Optional override for terminal mirroring.
    :returns: Uvicorn ``log_config`` suitable for ``uvicorn.run``.
    """
    import uvicorn.config

    from omnigent.process_logging import (
        DEFAULT_LOG_DATEFMT,
        DEFAULT_LOG_FORMAT,
        DEFAULT_LOG_PREFIX_FORMAT,
        effective_log_level,
        should_log_to_stderr,
        terminal_supports_color,
    )

    access_log_format = (
        DEFAULT_LOG_PREFIX_FORMAT + '%(client_addr)s - "%(request_line)s" %(status_code)s'
    )
    use_terminal_colors = terminal_supports_color()
    log_config = cast(dict[str, object], copy.deepcopy(uvicorn.config.LOGGING_CONFIG))
    formatters = cast(dict[str, object], log_config["formatters"])
    handlers = cast(dict[str, object], log_config["handlers"])
    loggers = cast(dict[str, object], log_config["loggers"])
    formatters["default"] = {
        "()": "omnigent.process_logging.TerminalLogFormatter",
        "fmt": DEFAULT_LOG_FORMAT,
        "datefmt": DEFAULT_LOG_DATEFMT,
        "use_colors": use_terminal_colors,
    }
    formatters["access"] = {
        "()": "omnigent.server.performance_metrics.RequestDurationAccessFormatter",
        "fmt": access_log_format,
        "datefmt": DEFAULT_LOG_DATEFMT,
        "use_colors": use_terminal_colors,
    }
    formatters["default_file"] = {
        "()": "omnigent.process_logging.TerminalLogFormatter",
        "fmt": DEFAULT_LOG_FORMAT,
        "datefmt": DEFAULT_LOG_DATEFMT,
        "use_colors": False,
    }
    formatters["access_file"] = {
        "()": "omnigent.server.performance_metrics.RequestDurationAccessFormatter",
        "fmt": access_log_format,
        "datefmt": DEFAULT_LOG_DATEFMT,
        "use_colors": False,
    }
    if log_path is not None:
        level_name = logging.getLevelName(effective_log_level())
        if not isinstance(level_name, str):
            level_name = "INFO"
        if log_to_stderr is None:
            mirror = should_log_to_stderr() or sys.stderr.isatty()
        else:
            mirror = log_to_stderr
        handlers["server_file"] = {
            "class": "logging.FileHandler",
            "formatter": "default_file",
            "filename": str(log_path),
            "encoding": "utf-8",
        }
        handlers["server_access_file"] = {
            "class": "logging.FileHandler",
            "formatter": "access_file",
            "filename": str(log_path),
            "encoding": "utf-8",
        }
        default_handlers: list[str] = []
        access_handlers: list[str] = []
        if mirror:
            handlers["server_terminal"] = {
                "()": "omnigent.process_logging.terminal_stream_handler",
                "formatter": "default",
                "level": level_name,
            }
            handlers["server_access_terminal"] = {
                "()": "omnigent.process_logging.terminal_stream_handler",
                "formatter": "access",
                "level": level_name,
            }
            default_handlers.append("server_terminal")
            access_handlers.append("server_access_terminal")
        loggers["uvicorn"] = {
            "handlers": [*default_handlers, "server_file"],
            "level": level_name,
            "propagate": False,
        }
        loggers["uvicorn.error"] = {
            "handlers": [*default_handlers, "server_file"],
            "level": level_name,
            "propagate": False,
        }
        loggers["uvicorn.access"] = {
            "handlers": [*access_handlers, "server_access_file"],
            "level": level_name,
            "propagate": False,
        }
    return log_config


# Path to the user-level global config file, analogous to ~/.gitconfig.
# Tests may set ``OMNIGENT_CONFIG_HOME`` to isolate subprocesses from a
# developer's real ``~/.omnigent/config.yaml``.
_CONFIG_HOME_ENV_VAR = "OMNIGENT_CONFIG_HOME"
_GLOBAL_CONFIG_PATH: Path = Path.home() / ".omnigent" / "config.yaml"

# Per-user state directories before / after the omniagents -> omnigent rename.
# All per-user state (config, registered agents, auth tokens, the host daemon
# pidfile, runner identity, native session state, logs) lives under
# :data:`_STATE_DIR`; :func:`_migrate_legacy_state_dir` relocates the old
# directory on first run. ``OMNIGENT_DATA_DIR`` is the data-isolation override
# a worktree / test sets; when present the user manages their own state and
# migration is skipped.
_STATE_DIR: Path = Path.home() / ".omnigent"
# Pre-rename state directories, newest first. The name evolved
# ``~/.omniagents`` -> ``~/.omnigents`` -> ``~/.omnigent``; migrate from the
# newest legacy directory that still exists.
_LEGACY_STATE_DIRS: tuple[Path, ...] = (
    Path.home() / ".omnigents",
    Path.home() / ".omniagents",
)
_DATA_DIR_ENV_VAR = "OMNIGENT_DATA_DIR"


def _migrate_legacy_state_dir() -> None:
    """
    One-time relocation of a pre-rename state directory to ``~/.omnigent``.

    Earlier releases stored all per-user state under ``~/.omniagents`` and then
    ``~/.omnigents`` as the name evolved. To avoid silently losing that state,
    move the newest surviving legacy directory to ``~/.omnigent`` on first run,
    but only when **all** of the following hold:

    - the new ``~/.omnigent`` does not yet exist (never clobber new state),
    - at least one directory in :data:`_LEGACY_STATE_DIRS` exists,
    - neither :data:`_CONFIG_HOME_ENV_VAR` nor :data:`_DATA_DIR_ENV_VAR` is set
      (an operator who redirects state elsewhere manages it themselves), and
    - no live host daemon is running out of that legacy directory -- moving its
      pidfile / socket dir out from under a running daemon would wedge it.

    On failure the migration is skipped with a warning rather than crashing the
    CLI; a fresh ``~/.omnigent`` is then created normally and the legacy
    directory is left untouched for the user to migrate by hand. Idempotent:
    once ``~/.omnigent`` exists this is a no-op.

    :returns: ``None``.
    """
    if _STATE_DIR.exists():
        return
    if os.environ.get(_CONFIG_HOME_ENV_VAR) or os.environ.get(_DATA_DIR_ENV_VAR):
        return
    legacy_src = next((d for d in _LEGACY_STATE_DIRS if d.exists()), None)
    if legacy_src is None:
        return

    # Guard: a daemon spawned by the old release may still be running with its
    # pidfile + unix socket under the legacy dir. Relocating those would leave
    # the daemon orphaned and the CLI unable to find it.
    legacy_pid_file = legacy_src / "host.pid"
    if legacy_pid_file.exists():
        try:
            first_line = legacy_pid_file.read_text(encoding="utf-8").strip().splitlines()[0]
            legacy_pid = int(first_line)
        except (ValueError, OSError, IndexError):
            legacy_pid = None
        if legacy_pid is not None and _pid_alive(legacy_pid):
            click.echo(
                f"Note: found pre-rename state at {legacy_src} but a host daemon "
                f"is still running from it; skipping migration. Run `{cli_invocation()} stop` "
                "and re-run to migrate, or move it manually to ~/.omnigent.",
                err=True,
            )
            return

    try:
        shutil.move(str(legacy_src), str(_STATE_DIR))
    except OSError as exc:
        click.echo(
            f"Note: could not migrate {legacy_src} to ~/.omnigent ({exc}); "
            f"starting with fresh state. Your old data is untouched at {legacy_src}.",
            err=True,
        )
        return
    click.echo(f"Migrated per-user state from {legacy_src} to ~/.omnigent.", err=True)


# Project-level config relative to cwd, analogous to .git/config.
# Resolved at call time so tests can control cwd.
_LOCAL_CONFIG_RELPATH: Path = Path(".omnigent") / "config.yaml"

# User-facing keys that ``omnigent config`` accepts. Most mirror ``run``
# options; session-title guidance configures server-owned metadata generation.
_AUTO_OPEN_CONVERSATION_CONFIG_KEY = "auto_open_conversation"
_GLOBAL_CONFIG_KEYS: frozenset[str] = frozenset(
    {
        "default_agent",
        "harness",
        "model",
        # OpenCode-specific default model (``provider/model``) the native
        # ``omni opencode`` TUI launches on; set via `omni setup` → OpenCode.
        "opencode_model",
        "server",
        "session_title_instructions",
        _AUTO_OPEN_CONVERSATION_CONFIG_KEY,
    }
)
_USER_LEVEL_ONLY_CONFIG_KEYS: frozenset[str] = frozenset(
    {"server", "default_agent", "session_title_instructions"}
)
_BOOLEAN_CONFIG_KEYS: frozenset[str] = frozenset({_AUTO_OPEN_CONVERSATION_CONFIG_KEY})
# A non-empty value overrides the ``server`` config key (see :func:`_load_effective_config`).
_SERVER_ENV_VAR = "OMNIGENT_SERVER"
_CONFIG_TRUE_VALUES: frozenset[str] = frozenset({"1", "true", "yes", "on"})
_CONFIG_FALSE_VALUES: frozenset[str] = frozenset({"0", "false", "no", "off"})
_ConfigValue: TypeAlias = (
    str | int | float | bool | list["_ConfigValue"] | dict[str, "_ConfigValue"] | None
)

_GLOBAL_AGENTS_DIR: Path = Path.home() / ".omnigent" / "agents"
_INTERNAL_BETA_DEFAULT_AGENT_NAME: str = "databricks_coding_agent.yaml"
_INTERNAL_BETA_BUNDLED_AGENTS: tuple[str, ...] = (
    "databricks_coding_agent.yaml",
    "knowledge_work_agent.yaml",
)
_HOST_DAEMON_STOP_GRACE_S = 5.0
_HOST_SESSION_STOP_MAX_WORKERS = 8
_HOST_SESSION_ACTIVE_STATUSES = frozenset({"running", "waiting"})
# How often ``omni upgrade`` re-polls the local server for in-flight
# (connected) sessions while draining before it stops the server.
_UPGRADE_DRAIN_POLL_S = 2.0
# When reusing an existing daemon, how long to let a live-but-offline daemon
# (re)establish its server tunnel before treating it as a zombie and
# respawning. Covers the daemon's reconnect backoff after a transient drop.
_DAEMON_RECONNECT_GRACE_S = 5.0
# Don't tear down a daemon younger than this for an offline tunnel: it may be
# a freshly-spawned daemon (possibly from a concurrent invocation) still
# bringing its tunnel up. Avoids racing/thrashing sibling invocations.
_DAEMON_REUSE_MIN_AGE_S = 6.0

_LOCAL_DAEMON_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_AUTH_TOKEN",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_BEDROCK_BASE_URL",
        "AWS_BEARER_TOKEN_BEDROCK",
        # M8 (security 2026-07-15): CLAUDE_CODE_OAUTH_TOKEN is listed in
        # HARNESS_CREDENTIAL_ENV_VARS (connect.py) for forwarding host->runner,
        # but _build_host_daemon_env (this file) only allows _RUNNER_ENV_ALLOWLIST
        # + _LOCAL_DAEMON_ENV_ALLOWLIST. CLAUDE_CODE_OAUTH_TOKEN is in neither,
        # so it is STRIPPED from the daemon env at launch. The daemon starts without it,
        # so _build_runner_env has no token to forward even though HARNESS_CREDENTIAL_ENV_VARS
        # includes it. Net effect: `claude setup-token` subscription auth never reaches
        # the claude subprocess under the claude-sdk harness on macOS local (non-cloud) runs.
        # Fix: add to the daemon allowlist so it survives the cli->daemon env strip.
        # Security: it's a credential, same class as ANTHROPIC_API_KEY which is already here.
        "CLAUDE_CODE_OAUTH_TOKEN",
        "CLAUDE_CODE_USE_BEDROCK",
        "CLAUDE_CODE_SKIP_BEDROCK_AUTH",
        "COHERE_API_KEY",
        "DEEPSEEK_API_KEY",
        "GEMINI_API_KEY",
        "GOOGLE_GEMINI_BASE_URL",
        "GOOGLE_API_KEY",
        "GROQ_API_KEY",
        "MISTRAL_API_KEY",
        "OMNIGENT_DATABASE_URI",
        "OPENAI_API_KEY",
        "OPENAI_BASE_URL",
        "OPENAI_ORG_ID",
        "OPENAI_ORGANIZATION",
        "OPENROUTER_API_KEY",
        "PERPLEXITY_API_KEY",
        "TOGETHER_API_KEY",
        "VOYAGE_API_KEY",
        "XAI_API_KEY",
    }
)
_LOCAL_DAEMON_ENV_PREFIXES: tuple[str, ...] = (
    "ANTHROPIC_DEFAULT_",
    "AZURE_OPENAI_",
    "DATABRICKS_",
    "MLFLOW_",
    "OTEL_",
    "OMNIGENT_",
    "OPENAI_",
)
_HOST_DAEMON_PROXY_ENV_ALLOWLIST: frozenset[str] = frozenset(
    {
        "http_proxy",
        "https_proxy",
        "all_proxy",
        "no_proxy",
    }
)
_HostJsonValue: TypeAlias = (
    str | int | float | bool | list["_HostJsonValue"] | dict[str, "_HostJsonValue"] | None
)
_HostJsonObject: TypeAlias = dict[str, _HostJsonValue]
_HostSessionRow: TypeAlias = dict[str, _HostJsonValue]
_HostPayload: TypeAlias = dict[str, _HostJsonValue]


def _effective_global_config_path() -> Path:
    """
    Return the path to the user-level Omnigent config.

    :returns: ``$OMNIGENT_CONFIG_HOME/config.yaml`` when the env
        override is set, otherwise :data:`_GLOBAL_CONFIG_PATH`.
    """
    return global_config_path(_GLOBAL_CONFIG_PATH)


def _display_path(path: Path) -> str:
    """
    Format a filesystem path for display, collapsing the home prefix to ``~``.

    A path under the user's home directory is shown as ``~/...`` for
    readability; anything else is shown as its plain string. Unlike a
    hardcoded ``~/.omnigent/...`` literal, this reflects the *actual*
    effective path — so a state dir outside ``$HOME`` (an
    ``OMNIGENT_CONFIG_HOME`` / ``OMNIGENT_DATA_DIR`` override) renders as
    its real location rather than a misleading ``~``.

    :param path: The path to display, e.g.
        ``Path("/Users/alice/.omnigent/logs/server/server-ab12.log")``.
    :returns: ``"~/.omnigent/..."`` when *path* is under ``$HOME``,
        otherwise ``str(path)``.
    """
    try:
        return f"~/{path.relative_to(Path.home())}"
    except ValueError:
        # Not under $HOME (e.g. an OMNIGENT_DATA_DIR outside home).
        return str(path)


def _display_config_path(path: Path) -> str:
    """
    Format a config path for display, collapsing the home prefix to ``~``.

    Thin wrapper over :func:`_display_path` kept for call-site readability
    where the path is specifically the effective config file.

    :param path: The config path to display, e.g.
        ``Path("/Users/alice/.omnigent/config.yaml")``.
    :returns: ``"~/.omnigent/config.yaml"`` when *path* is under
        ``$HOME``, otherwise ``str(path)``.
    """
    return _display_path(path)


def _load_global_config() -> dict[str, Any]:  # type: ignore[explicit-any]
    """
    Load the global omnigent config from ``~/.omnigent/config.yaml``.

    Returns an empty dict when the file does not exist or is empty.
    Top-level default keys (``default_agent``, ``server``,
    ``model``, ``harness``) hold plain string values.  The optional
    ``auto_open_conversation`` key is a boolean. The optional
    ``auth:`` key holds a nested mapping —
    ``{"type": "databricks", "profile": "oss"}`` or
    ``{"type": "api_key", "api_key": "…"}`` — written by
    ``omnigent setup`` and used by the runtime to supply executor
    credentials when an agent spec does not declare ``executor.auth``.

    :returns: Parsed YAML as a dict, e.g.
        ``{"default_agent": "examples/hello_world.yaml",
        "auth": {"type": "databricks", "profile": "oss"}}``.
    """
    return load_global_config(_effective_global_config_path())


def _load_local_config() -> dict[str, Any]:  # type: ignore[explicit-any]
    """
    Load the project-level config from ``.omnigent/config.yaml`` in cwd.

    Returns an empty dict when the file does not exist or is empty.

    :returns: Parsed YAML as a dict.
    """
    return load_local_config(Path.cwd() / _LOCAL_CONFIG_RELPATH)


def _load_effective_config() -> dict[str, Any]:  # type: ignore[explicit-any]
    """
    Merge global and project-level config.

    Project defaults override user defaults, except harness executables and
    arguments, which remain user-owned. Projects may select the default harness.
    :func:`omnigent.config._merge_effective_config` applies this boundary.

    The ``OMNIGENT_SERVER`` env var overrides the ``server`` key, so a wrapper
    can point every subcommand at one server by exporting a single env var
    instead of adding ``--server`` to each command. Callers check an explicit
    ``--server`` before falling back to this config, so it wins over the env var.

    :returns: Merged config dict.
    """
    cfg = resolve_effective_config(_load_global_config(), _load_local_config()).config
    server_env = os.environ.get(_SERVER_ENV_VAR)
    if server_env:
        cfg["server"] = server_env
    return cfg


def _peek_default_agent_harness(target: str) -> str | None:
    """
    Return the canonical harness declared by a default-agent YAML, or ``None``.

    Reads ``executor.harness`` / ``executor.type`` from a local YAML path so
    :func:`_resolve_default_agent_target` can compare it to an explicit
    ``--harness``. Returns ``None`` for URLs, missing/unreadable files, or
    specs that declare no harness — the caller treats ``None`` as "cannot
    confirm a match".

    :param target: The configured ``default_agent`` value, e.g.
        ``"/Users/me/.omnigent/agents/databricks_coding_agent.yaml"``.
    :returns: The canonical harness, e.g. ``"openai-agents-sdk"``, or ``None``.
    """
    if "://" in target:
        return None
    path = Path(target).expanduser()
    if not path.is_file():
        return None
    try:
        raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    if not isinstance(raw, dict):
        return None
    executor = raw.get("executor")
    if not isinstance(executor, dict):
        return None
    declared = executor.get("harness") or executor.get("type")
    if not isinstance(declared, str) or not declared:
        return None
    return canonicalize_harness(declared) or declared


@dataclass(frozen=True)
class _FirstRunPlan:
    """The harness + optional default agent a bare ``run`` should launch.

    Derived fresh from the configured credentials on each bare ``run`` and
    never persisted (see :func:`_resolve_first_run_plan`).

    :param harness: The canonical harness id to launch, e.g. ``"claude-sdk"``.
    :param agent: The default agent target to launch (the bundled polly path
        for Claude), or ``None`` for a bare harness REPL (codex / pi).
    """

    harness: str
    agent: str | None


def _bundled_example_path(name: str) -> str:
    """Return the filesystem path to a bundled example agent directory.

    Located via the packaged ``omnigent.resources.examples`` (symlinks to
    ``examples/<name>`` in a dev checkout, real directories in an installed
    wheel), mirroring how the model catalog is located.

    :param name: Bundled example directory name, e.g. ``"polly"``.
    :returns: Absolute path string to the agent directory.
    """
    import importlib.resources

    resource = importlib.resources.files("omnigent.resources.examples").joinpath(name)
    # On a no-symlink Windows checkout the packaged symlink is a stub text file;
    # dereference it to the real examples/<name> directory.
    return str(resolve_repo_symlink(Path(str(resource))))


def _pick_first_run_harness() -> _FirstRunPlan | None:
    """Pick the harness a bare first ``run`` should launch, by configured creds.

    Priority Claude → Codex → Pi over the ambient-merged config (a detected env
    key / CLI login counts as configured). Claude gets the bundled polly
    orchestrator as its default agent; Codex / Pi launch a bare harness REPL.
    Shared with ``configure harnesses`` via
    :func:`~omnigent.onboarding.provider_config.default_provider_for_harness`,
    so the two surfaces agree on "what's configured".

    :returns: A :class:`_FirstRunPlan`, or ``None`` when no harness has a usable
        credential.
    """
    from omnigent.onboarding.detected import effective_config_with_detected
    from omnigent.onboarding.provider_config import (
        default_provider_for_harness,
        load_config,
    )

    config = effective_config_with_detected(load_config())
    if default_provider_for_harness(config, "claude-sdk") is not None:
        return _FirstRunPlan(harness="claude-sdk", agent=_bundled_example_path("polly"))
    if default_provider_for_harness(config, "codex") is not None:
        return _FirstRunPlan(harness="codex", agent=None)
    if default_provider_for_harness(config, "pi") is not None:
        return _FirstRunPlan(harness="pi", agent=None)
    # Kimi authenticates against its own backend (``kimi login`` OAuth or a
    # Moonshot API key) rather than the ambient-detected provider config, so
    # ``default_provider_for_harness`` can't gate it. Fall back to "binary
    # installed" as the readiness proxy: the executor will fail loud at the
    # first turn if no provider is actually configured.
    from omnigent.onboarding.harness_install import KIMI_KEY, harness_cli_installed

    if harness_cli_installed(KIMI_KEY):
        return _FirstRunPlan(harness="kimi", agent=None)
    return None


def _resolve_first_run_plan() -> _FirstRunPlan | None:
    """Resolve the harness + default agent for a bare ``omnigent run``.

    Adopts ambient-detected credentials, then picks a harness from what's
    configured (Claude→polly / Codex / Pi). When nothing is configured,
    prints a notice, drops the user into ``configure harnesses``, then
    re-checks once.

    The pick is **deliberately not persisted** as a global default: it is
    derived state, recomputed on every bare ``run`` from the *current*
    credentials. So a user who starts with only Codex (→ a codex REPL) and
    later adds Claude is promoted to polly on their next bare ``run`` —
    keeping polly as the primary experience — rather than being pinned to
    the earlier fallback. An *explicit* default (a user-set global
    ``harness`` / ``default_agent``, or ``run <agent>`` / ``--harness``)
    still short-circuits this path upstream and is always honored.

    :returns: The chosen :class:`_FirstRunPlan`, or ``None`` when the user still
        has no configured harness after the configure step — the caller exits
        cleanly rather than erroring.
    """
    # Adopt any ambient creds so a detected key/login becomes a real provider
    # default, exactly as opening `configure harnesses` does (and announce what
    # was auto-configured, so a never-set-up user sees which credentials we
    # picked up). This persists *credentials* (the provider layer), NOT the
    # agent/harness pick — the pick stays ephemeral so it tracks whatever creds
    # are currently available.
    _adopt_ambient_credentials()

    plan = _pick_first_run_harness()
    if plan is None:
        ui.warn("Found no harnesses configured.")
        _run_configure_harnesses_interactive()
        plan = _pick_first_run_harness()
    return plan


def _resolve_default_agent_target(
    default_agent: str | None,
    requested_harness: str | None,
) -> str | None:
    """
    Decide the ``run`` target when no AGENT was passed on the command line.

    - No ``default_agent`` → ``None`` (the no-AGENT ``--harness`` launcher
      builds an ad-hoc spec, or ``run`` errors when no harness either).
    - No ``--harness`` → the ``default_agent`` (the configured default
      experience, unchanged).
    - ``--harness X`` given with a ``default_agent`` whose harness is ``Y``:
      use the ``default_agent`` when ``Y == X`` (harness matches, so the user
      gets their richer configured agent); otherwise **warn** and return
      ``None`` so a minimal built-in ``X`` agent launches instead of forcing
      ``X`` onto a ``Y``-shaped spec (which would, e.g., point claude-sdk at a
      gpt model and 400 with an API-type mismatch). When ``Y`` can't be
      determined, fall back to the minimal launcher silently (can't assert a
      mismatch, but also can't confirm a match).

    :param default_agent: The configured ``default_agent`` value, or ``None``.
    :param requested_harness: The explicit ``--harness`` value, or ``None``.
    :returns: The target to run (``default_agent`` path) or ``None`` to use
        the no-AGENT launcher.
    """
    if not default_agent:
        return None
    if requested_harness is None:
        return default_agent
    requested = canonicalize_harness(requested_harness) or requested_harness
    default_harness = _peek_default_agent_harness(str(default_agent))
    if default_harness == requested:
        return default_agent
    if default_harness is not None:
        click.echo(
            f"omnigent: default agent '{default_agent}' uses harness "
            f"{default_harness!r}, but you specified --harness {requested!r}; "
            f"launching a minimal built-in {requested!r} agent instead.",
            err=True,
        )
    return None


def _parse_config_bool(key: str, value: _ConfigValue) -> bool:
    """
    Parse a boolean value from YAML or ``omnigent config KEY=VALUE``.

    :param key: Config key being parsed, e.g.
        ``"auto_open_conversation"``.
    :param value: Raw value from YAML or CLI parsing, e.g. ``"true"``.
    :returns: Parsed boolean value.
    :raises click.ClickException: If *value* is not a supported boolean.
    """
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        normalized = value.strip().lower()
        if normalized in _CONFIG_TRUE_VALUES:
            return True
        if normalized in _CONFIG_FALSE_VALUES:
            return False
    raise click.ClickException(
        f"Config key {key!r} must be a boolean (true/false, yes/no, on/off, or 1/0)."
    )


def _resolve_auto_open_conversation_setting(cfg: dict[str, Any]) -> bool | None:  # type: ignore[explicit-any]
    """
    Resolve the explicit ``auto_open_conversation`` config value, if set.

    Tri-state on purpose so callers can distinguish "the user has not
    expressed a preference" (``None``) from an explicit opt-in/opt-out.
    ``omnigent run`` uses this to default the browser-open ON for
    interactive launches while still honoring an explicit
    ``auto_open_conversation: false``; see :func:`run`.

    :param cfg: Effective config dict from :func:`_load_effective_config`,
        e.g. ``{"auto_open_conversation": True}``.
    :returns: ``True`` / ``False`` when the key is present, or ``None``
        when the user has not configured it.
    :raises click.ClickException: If the configured value is not a
        supported boolean.
    """
    raw = cfg.get(_AUTO_OPEN_CONVERSATION_CONFIG_KEY)
    if raw is None:
        return None
    return _parse_config_bool(_AUTO_OPEN_CONVERSATION_CONFIG_KEY, raw)


def _resolve_auto_open_conversation_from_config(cfg: dict[str, Any]) -> bool:  # type: ignore[explicit-any]
    """
    Resolve whether CLI launches should open conversation URLs.

    Defaults to ``False`` when the user has not configured the key.
    ``omnigent run`` does not use this resolver — it defaults the
    browser-open ON for interactive launches via
    :func:`_resolve_auto_open_conversation_setting`.

    :param cfg: Effective config dict from :func:`_load_effective_config`,
        e.g. ``{"auto_open_conversation": True}``.
    :returns: ``True`` when conversation links should be opened
        automatically.
    :raises click.ClickException: If the configured value is not a
        supported boolean.
    """
    setting = _resolve_auto_open_conversation_setting(cfg)
    return setting if setting is not None else False


def _normalize_harness_scalar_on_write(
    cfg: dict[str, object],
    path: Path,
) -> bool:
    """Migrate a legacy scalar ``harness:`` to the mapping form in *cfg*.

    Rewrites ``cfg["harness"]`` from a plain string (``harness: claude-sdk``)
    to ``{"default": <str>}`` in place, preserving any per-harness overrides
    that a prior write may already have introduced under a partial mapping.
    Returns ``True`` when a scalar was actually migrated so the caller can
    emit the one-time notice. A no-op when ``harness`` is already a mapping,
    absent, or not a string. Behavior is unchanged by the migration — the
    scalar was the default, and ``{"default": <scalar>}`` means the same.

    :param cfg: The config dict about to be written (mutated in place).
    :param path: The config file path (for the one-time notice message).
    :returns: ``True`` iff a scalar was migrated.
    """
    raw = cfg.get("harness")
    if not isinstance(raw, str):
        return False
    cfg["harness"] = {"default": raw}
    click.echo(
        f"omnigent: migrated `harness:` to the new mapping form in {path} (behavior unchanged)",
        err=True,
    )
    return True


def _save_global_config(  # type: ignore[explicit-any]
    # Any (matching the yaml-boundary helpers above): config values are
    # heterogeneous YAML scalars and nested mappings — e.g. the providers:
    # block, whose entries come back as dict[str, object] from
    # provider_entry_settings / set_default_provider. _ConfigValue can't
    # express that interop without invariance errors against those object
    # returns, so this stays the same Any boundary _load_*_config uses.
    settings: Mapping[str, Any],
    unset_keys: tuple[str, ...] = (),
    deep_merge_keys: tuple[str, ...] = (),
) -> None:
    """
    Merge *settings* into ``~/.omnigent/config.yaml`` and remove any
    keys listed in *unset_keys*.

    Creates the ``~/.omnigent/`` directory if it does not exist.
    Values may be plain strings, booleans, or nested mappings (the
    ``auth:`` block written by ``omnigent setup``, or a ``providers:``
    block written by ``omnigent setup --no-internal-beta``).

    By default every key in *settings* **replaces** the existing value
    wholesale (a shallow ``dict.update``). For keys listed in
    *deep_merge_keys*, the incoming mapping is instead merged one level
    deep into the existing mapping for that key — so passing a single
    provider under ``providers:`` adds/updates that one entry without
    dropping the others. Use the default (shallow replace) when the new
    mapping must become the *entire* block (e.g. after
    :func:`~omnigent.onboarding.provider_config.set_default_provider`,
    which clears sibling ``default`` flags a deep-merge could not reach).

    :param settings: Key/value pairs to set, e.g.
        ``{"default_agent": "/abs/path/agent.yaml",
        "auto_open_conversation": True,
        "auth": {"type": "databricks", "profile": "oss"}}``.
    :param unset_keys: Keys to remove from the config, e.g.
        ``("server",)``.
    :param deep_merge_keys: Keys whose mapping value should be merged
        one level deep into the existing mapping rather than replacing
        it, e.g. ``("providers",)`` to add one provider entry without
        dropping the rest.
    """
    cfg = _load_global_config()
    for key, value in settings.items():
        if key in deep_merge_keys and isinstance(value, Mapping):
            existing = cfg.get(key)
            merged = dict(existing) if isinstance(existing, Mapping) else {}
            merged.update(value)
            cfg[key] = merged
        else:
            cfg[key] = value
    for key in unset_keys:
        cfg.pop(key, None)
    path = _effective_global_config_path()
    _normalize_harness_scalar_on_write(cfg, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, default_flow_style=False, sort_keys=True)


def _materialize_bundled_example(name: str) -> Path:
    """
    Copy a single bundled example YAML into the user config dir.

    ``uv tool install`` installs package files, not the repository checkout, so the
    top-level ``examples/<name>`` paths are not available to users. Materialize a
    user-editable copy under ``~/.omnigent/agents`` and never overwrite an
    existing file so local edits survive reinstalls and reruns.

    :param name: Filename of the bundled example (e.g.
        ``"databricks_coding_agent.yaml"``).
    :returns: Absolute path to the materialized agent YAML.
    """
    agent_path = _GLOBAL_AGENTS_DIR / name
    if agent_path.exists():
        return agent_path

    agent_path.parent.mkdir(parents=True, exist_ok=True)
    resource = resources.files("omnigent.resources.examples").joinpath(name)
    text = resource.read_text(encoding="utf-8")
    executable_placeholder = "__OMNIGENT_PYTHON_EXECUTABLE__"
    text = text.replace('"${OMNIGENT_HOME:-$PWD}/.venv/bin/python"', executable_placeholder)
    text = text.replace("${OMNIGENT_HOME:-$PWD}/.venv/bin/python", executable_placeholder)
    text = text.replace(".venv/bin/python", sys.executable)
    text = text.replace(executable_placeholder, sys.executable)
    agent_path.write_text(text, encoding="utf-8")
    return agent_path


def _materialize_internal_beta_agents() -> Path:
    """
    Materialize every bundled internal-beta example and return the default's path.

    :returns: Absolute path to the default agent YAML
        (:data:`_INTERNAL_BETA_DEFAULT_AGENT_NAME`).
    """
    default_path: Path | None = None
    for name in _INTERNAL_BETA_BUNDLED_AGENTS:
        path = _materialize_bundled_example(name)
        if name == _INTERNAL_BETA_DEFAULT_AGENT_NAME:
            default_path = path
    assert default_path is not None, (
        f"_INTERNAL_BETA_BUNDLED_AGENTS must include {_INTERNAL_BETA_DEFAULT_AGENT_NAME}"
    )
    return default_path


def _save_local_config(
    settings: Mapping[str, object],
    unset_keys: tuple[str, ...] = (),
    deep_merge_keys: tuple[str, ...] = (),
) -> None:
    """
    Merge *settings* into ``.omnigent/config.yaml`` in cwd and remove
    any keys listed in *unset_keys*.

    Creates the ``.omnigent/`` directory if it does not exist. Mirrors
    :func:`_save_global_config`: keys in *deep_merge_keys* are merged one
    level deep into the existing mapping (used by ``config set harness=``)
    so a per-harness default can be set without dropping existing
    per-harness overrides; every other key is a shallow replace.

    :param settings: Key/value pairs to set, e.g.
        ``{"default_agent": "examples/agent.yaml",
        "auto_open_conversation": True}``.
    :param unset_keys: Keys to remove from the config, e.g. ``("server",)``.
    :param deep_merge_keys: Keys whose mapping value should be merged one
        level deep into the existing mapping rather than replacing it,
        e.g. ``("harness",)``.
    """
    path = Path.cwd() / _LOCAL_CONFIG_RELPATH
    cfg = _load_local_config()
    for key, value in settings.items():
        if key in deep_merge_keys and isinstance(value, Mapping):
            existing = cfg.get(key)
            merged = dict(existing) if isinstance(existing, Mapping) else {}
            merged.update(value)
            cfg[key] = merged
        else:
            cfg[key] = value
    for key in unset_keys:
        cfg.pop(key, None)
    _normalize_harness_scalar_on_write(cfg, path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        yaml.safe_dump(cfg, f, default_flow_style=False, sort_keys=True)


def _default_db_uri() -> str:
    """Default DB URI for ``omnigent server`` — the machine-global
    ``<data_dir>/chat.db``.

    Resolves to the same path the ``omnigent run`` daemon spawns its
    local server against (``_local_data_dir()``, honoring
    ``OMNIGENT_DATA_DIR`` → else ``~/.omnigent``). Pinning ``server``
    to the same DB as ``run`` means there is **one local DB — and so one
    accounts admin — per machine**, instead of a fresh CWD-relative
    ``omnigent.db`` (and a fresh admin) for every directory you launch
    from. ``--database-uri`` / the config file still override.

    :returns: e.g. ``"sqlite:////home/alice/.omnigent/chat.db"``.
    """
    from omnigent.host.local_server import _local_data_dir

    return f"sqlite:///{_local_data_dir() / 'chat.db'}"


def _default_space_location() -> str:
    """Default space directory for ``omnigent server`` — ``<data_dir>/spaces``.

    Beside the default database and artifacts, so ``OMNIGENT_DATA_DIR`` isolates
    spaces too. The config file's ``space_location`` overrides it.

    :returns: e.g. ``"/home/alice/.omnigent/spaces"``.
    """
    from omnigent.host.local_server import _local_data_dir

    return str(_local_data_dir() / "spaces")


def _warn_retired_gadget_location(cfg: dict[str, Any]) -> None:  # type: ignore[explicit-any]
    """Warn when a pre-rename config still sets ``gadget_location``.

    The value is ignored: it neither names where spaces are kept nor falls back
    to the old gadget directory. :func:`_space_location` and the account
    migration both read the server config, so both warn through this.
    """
    if "gadget_location" in cfg:
        logging.getLogger(__name__).warning(
            "gadget_location has been retired; use space_location (the old value is ignored)"
        )


def _space_location(cfg: dict[str, Any], config_path: str | None) -> str:  # type: ignore[explicit-any]
    """Where ``omnigent server`` keeps spaces for this config.

    The config's ``space_location``, relative to the config file, or the default.

    :param cfg: The server config, as :func:`_load_config` reads it.
    :param config_path: The config file it came from, or ``None``.
    :returns: e.g. ``"/srv/omnigent/spaces"``.
    """
    _warn_retired_gadget_location(cfg)
    location = cfg.get("space_location") or _default_space_location()
    if config_path and not Path(location).is_absolute():
        location = str(Path(config_path).parent / location)
    return location


def _default_artifact_location() -> str:
    """Default artifact dir for ``omnigent server`` — ``<data_dir>/artifacts``.

    Kept in lock-step with :func:`_default_db_uri` so a default-config
    ``omnigent server`` and ``omnigent run`` share one coherent
    machine-global instance (same DB *and* same artifacts) — otherwise a
    conversation created by one would reference files the other can't
    resolve. ``--artifact-location`` / the config file still override.

    :returns: e.g. ``"/home/alice/.omnigent/artifacts"``.
    """
    from omnigent.host.local_server import _local_data_dir

    return str(_local_data_dir() / "artifacts")


def _display_db_uri(db_uri: str) -> str:
    """Render a DB URI for display with any embedded credential masked.

    The server banner and maintenance reports reach container logs, log
    shippers, and support bundles, so a password-bearing URL must not be
    echoed verbatim — even when the operator kept it out of ``ps`` by
    passing it via the environment.

    :param db_uri: The resolved store DB URI, e.g.
        ``"postgresql://omnigent:pw@db:5432/omnigent"``.
    :returns: The URI with the password replaced by ``***``, or the
        original string when it is not a parseable SQLAlchemy URL.
    """
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError

    try:
        return make_url(db_uri).render_as_string(hide_password=True)
    except ArgumentError:
        # A malformed URI is surfaced by the engine on connect; display
        # keeps whatever the operator provided rather than failing here.
        return db_uri


def _ensure_sqlite_parent_dir(db_uri: str) -> None:
    """Create the parent directory of a SQLite DB file if it's missing.

    SQLite creates the ``.db`` file on first connect but **not** its
    parent directory — an absent parent raises ``sqlite3.OperationalError:
    unable to open database file``. The default ``server`` DB now lives at
    ``<data_dir>/chat.db`` (machine-global, honoring ``OMNIGENT_DATA_DIR``),
    so a first-ever run — or any run after the data dir was cleared — must
    create that dir before the stores connect. The daemon-spawned server
    handles this in ``ensure_local_omnigent_server``; this is the equivalent for
    the foreground ``omnigent server`` command.

    No-op for non-SQLite URIs (Postgres etc.) and for in-memory SQLite.

    :param db_uri: The resolved store DB URI, e.g.
        ``"sqlite:////home/alice/.omnigent/chat.db"`` or
        ``"postgresql://host/db"``.
    :returns: None.
    """
    from sqlalchemy.engine import make_url

    url = make_url(db_uri)
    if url.get_backend_name() != "sqlite":
        return
    # url.database is the filesystem path for file-backed SQLite, None or
    # ":memory:" for in-memory — neither needs a parent dir.
    if not url.database or url.database == ":memory:":
        return
    Path(url.database).parent.mkdir(parents=True, exist_ok=True)


def _require_existing_sqlite_db(db_uri: str) -> None:
    """Reject a file-backed SQLite URL whose database file does not exist.

    SQLite creates a missing file on first connect (silently "upgrading" a
    brand-new empty database) and dies with a raw ``sqlite3.OperationalError:
    unable to open database file`` when the parent directory is absent. An
    upgrade only makes sense for an existing database, so fail fast with an
    actionable message naming the missing path instead.

    No-op for non-SQLite URLs and in-memory SQLite.

    :param db_uri: SQLAlchemy database URL, e.g.
        ``"sqlite:////absolute/path/to/chat.db"``.
    :raises click.ClickException: If the URL is malformed, or points at a
        file-backed SQLite database whose file does not exist.
    """
    from sqlalchemy.engine import make_url
    from sqlalchemy.exc import ArgumentError

    try:
        url = make_url(db_uri)
    except ArgumentError as exc:
        raise click.ClickException(f"Invalid database URL {db_uri!r}: {exc}") from exc
    if url.get_backend_name() != "sqlite":
        return
    # ``url.database`` is the filesystem path for file-backed SQLite; None or
    # ":memory:" mean in-memory, which has no file to check.
    if not url.database or url.database == ":memory:":
        return
    db_path = Path(url.database)
    if not db_path.exists():
        raise click.ClickException(
            f"Database file {str(db_path)!r} does not exist. Check the path in "
            f"the database URL — db-upgrade upgrades an existing Omnigent "
            f"database and will not create one."
        )


def _needs_dedicated_server_record(host: str) -> bool:
    """Whether a dedicated server bound to *host* must record its port for the desktop.

    The desktop's loopback browser views can reach any loopback bind, and a
    single-user server answers requests without a login on any bind, so both
    need a record for the desktop to refuse the port.

    :param host: Bind host, e.g. ``"::1"`` or ``"0.0.0.0"``.
    :returns: ``True`` when the server's port must be recorded.
    """
    # The CLI loads ``omnigent.server`` only when a command needs it, to keep startup light.
    from omnigent.server.auth import (
        bind_host_is_loopback,
        env_var_is_truthy,
    )

    return bind_host_is_loopback(host) or env_var_is_truthy("OMNIGENT_LOCAL_SINGLE_USER")


def _apply_bind_auth_defaults(host: str) -> None:
    """Set auth env defaults from the server's bind interface.

    The bind address is the discriminator for the *implicit* (env-unset)
    auth posture. Explicit operator choices always win — an
    ``OMNIGENT_AUTH_PROVIDER`` keeps header/oidc,
    ``OMNIGENT_AUTH_ENABLED`` pins auth on/off, and a truthy
    ``OMNIGENT_LOCAL_SINGLE_USER`` declares a single-user server.

    Decision matrix for the env-unset default:

    - **Loopback** (``127.0.0.1`` / ``localhost`` / ``::1``) + header
      default → set ``OMNIGENT_LOCAL_SINGLE_USER=1``: the no-login
      header-mode ``"local"`` fallback. The user's own machine, no proxy
      to inject identity — same posture as the daemon / ``omnigent run``
      spawn paths.
    - **Non-loopback** (``0.0.0.0``, a network-exposed deploy) + no
      explicit auth → set ``OMNIGENT_AUTH_ENABLED=1``: accounts (login)
      mode. For an end user binding to a network interface there's no
      realistic way to inject an identity header, so we opt them into
      login. First-admin setup happens via the web Create-admin form
      (the server boots and serves; no terminal prompt). Mirrors the
      Docker/Cloudflare/k8s entrypoints.
    - **Non-loopback + a truthy ``OMNIGENT_LOCAL_SINGLE_USER``** → leave
      header mode alone and warn via
      :func:`~omnigent.server.auth.warn_if_single_user_exposed`. The
      operator declared a single-operator server, so auto-enabling
      accounts would route identity through
      :meth:`UnifiedAuthProvider._check_cookie`, where neither the
      ``"local"`` fallback nor the identity header is reachable — 401 on
      every request and 403 on the host tunnel, a total outage rather
      than a login prompt.

    Uses ``setdefault`` throughout so an operator's explicit value wins.
    Must run before ``create_auth_provider()``, which reads these vars.

    :param host: The resolved bind host, e.g. ``"127.0.0.1"`` or
        ``"0.0.0.0"``.
    :returns: None.
    """
    from omnigent.server.auth import (
        bind_host_is_loopback,
        env_var_is_truthy,
        resolve_auth_source,
        warn_if_single_user_exposed,
    )

    _is_loopback_bind = bind_host_is_loopback(host)
    # Compose-style deploys pass OMNIGENT_AUTH_PROVIDER as an empty
    # string when unset ("${VAR:-}"), so empty and missing both mean
    # "not explicitly pinned".
    _raw_auth_provider = os.environ.get("OMNIGENT_AUTH_PROVIDER")
    _auth_provider_explicit = bool(_raw_auth_provider and _raw_auth_provider.strip())

    # Loopback + header default → single-user marker (no login).
    if _is_loopback_bind and not _auth_provider_explicit and resolve_auth_source() == "header":
        os.environ.setdefault("OMNIGENT_LOCAL_SINGLE_USER", "1")

    # Only truthy counts: LOCAL_SINGLE_USER=0 is an explicit opt-out and must
    # not suppress the accounts auto-enable below.
    _single_user_requested = env_var_is_truthy("OMNIGENT_LOCAL_SINGLE_USER")

    # Non-loopback + no explicit auth → accounts (login) mode.
    _auth_enabled_explicit = bool(os.environ.get("OMNIGENT_AUTH_ENABLED", "").strip())
    if (
        not _is_loopback_bind
        and not _auth_provider_explicit
        and not _auth_enabled_explicit
        and not _single_user_requested
    ):
        os.environ.setdefault("OMNIGENT_AUTH_ENABLED", "1")
        click.echo(
            f"  ⚠ Binding to non-local interface {host}: enabling accounts "
            "(login) mode to prevent unauthorized access.\n"
            "    Open the server URL in a browser to create the first admin "
            "account.\n"
            "    Set OMNIGENT_AUTH_ENABLED=0 first to override and stay in "
            "single-user mode.",
            err=True,
        )
    else:
        # Self-gates on a reachable bind and a resolved source of "header".
        _exposure = warn_if_single_user_exposed(host)
        if _exposure:
            click.echo(f"  ⚠ {_exposure}", err=True)


def _create_memory_store(
    backend: str | None,
    db_uri: str,
    memory_config: object,
    *,
    schema_policy: SchemaPolicy = "create",
) -> Any:  # type: ignore[explicit-any]  # returns MemoryStore (optional deps)
    """
    Create the long-term memory backend.

    The ``--memory-backend`` flag wins over ``memory.backend`` in the config file;
    the default is :class:`SqlAlchemyMemoryStore` on *db_uri*. The Hindsight
    credential is a secret *reference* (``env:`` or ``keychain:``) resolved here on
    the server, never read from agent specs or sent to a sandbox::

        memory:
          backend: hindsight
          hindsight:
            api_url: https://api.hindsight.vectorize.io   # optional
            api_key: env:HINDSIGHT_API_KEY

    :param backend: ``"sqlalchemy"``, ``"hindsight"``, ``"databricks"`` or ``None``.
    :param db_uri: The server database, used by the SQLAlchemy backend.
    :param memory_config: The config file's ``memory`` block, or ``None``.
    :returns: A :class:`omnigent.stores.memory_store.MemoryStore`.
    :raises click.ClickException: On an unknown backend or incomplete backend configuration.
    """
    from omnigent.errors import OmnigentError
    from omnigent.stores.memory_store import create_memory_store

    try:
        return create_memory_store(backend, db_uri, memory_config, schema_policy=schema_policy)
    except (ValueError, OmnigentError) as exc:
        raise click.ClickException(str(exc)) from exc


def _create_artifact_store(location: str) -> Any:  # type: ignore[explicit-any]  # returns ArtifactStore protocol (optional deps)
    """
    Create an artifact store based on the location URI scheme.

    ``dbfs:/Volumes/...`` URIs use
    :class:`DatabricksVolumesArtifactStore` (requires
    ``databricks-sdk``). All other locations use
    :class:`LocalArtifactStore`.

    :param location: Artifact storage location, e.g.
        ``"./artifacts"`` for local or
        ``"dbfs:/Volumes/cat/schema/vol"`` for UC Volumes.
    :returns: An :class:`ArtifactStore` instance.
    """
    if location.startswith("dbfs:/Volumes/"):
        from omnigent.stores.artifact_store.databricks_volumes import (
            DatabricksVolumesArtifactStore,
        )

        return DatabricksVolumesArtifactStore(location)

    from omnigent.stores.artifact_store.local import LocalArtifactStore

    return LocalArtifactStore(location)


def _preregister_agent(  # type: ignore[explicit-any]  # agent_store / artifact_store / agent_cache typed Any to avoid import cycle
    agent_source: Path,
    agent_store: Any,
    artifact_store: Any,
    agent_cache: Any,
) -> str | None:
    """
    Register an agent from a directory or standalone YAML file.

    Materializes *agent_source* into a uniform bundle directory via
    :func:`omnigent.spec.materialize_bundle`, tars it, validates
    the spec, and creates (or replaces) the agent in the store. This
    runs at server startup for each ``--agent`` flag.

    :param agent_source: Either an agent-image directory containing
        ``config.yaml`` (standard omnigent shape) or a standalone
        omnigent YAML file (e.g.
        ``examples/coding_supervisor.yaml``). The file-vs-directory
        branch lives inside ``materialize_bundle``; this function
        operates uniformly on a directory downstream of it.
    :param agent_store: The AgentStore for agent metadata.
    :param artifact_store: The ArtifactStore for bundle storage.
    :param agent_cache: The AgentCache. Required so the on-disk
        extracted-bundle tier (cache_dir/<agent_id>/) is swapped
        in lockstep with the artifact-store update — otherwise a
        persistent session reuses the prior extraction and any
        newly-added local-tool files (or other bundle edits) are
        silently ignored on the next request.
    :returns: The registered agent id, or ``None`` if the source
        spec has no name and is skipped.
    """
    import gzip
    import hashlib
    import io
    import tarfile

    from omnigent.db.utils import generate_agent_id
    from omnigent.spec import load, materialize_bundle

    with tempfile.TemporaryDirectory() as tmpdir:
        bundle_dir = materialize_bundle(agent_source, Path(tmpdir) / "bundle")

        # Build tarball in memory from the materialized bundle dir.
        # ``arcname="."`` puts the contents at the tarball root so
        # extraction produces the same shape ``spec.load`` expects.
        # Pin gzip mtime so sha256(bundle_bytes) is deterministic across calls.
        buf = io.BytesIO()
        with (
            gzip.GzipFile(fileobj=buf, mode="wb", mtime=0) as gz,
            tarfile.open(fileobj=gz, mode="w") as tar,
        ):
            tar.add(str(bundle_dir), arcname=".")
        bundle_bytes = buf.getvalue()

        # Validate via the materialized directory directly — cheaper
        # than round-tripping through extract.
        spec = load(bundle_dir)

    if spec.name is None:
        click.echo(f"  warning: {agent_source} has no name, skipping")
        return None

    # Fail loud now if a guardrail function policy can't be resolved
    # from sys.path. Input policies evaluate in the server process, so
    # an unresolvable path would otherwise fail-closed deny every turn
    # on this agent with a generic "policy evaluation error" — and the
    # agent would still register, giving the operator no signal until
    # the first message.
    _validate_agent_policy_functions(spec, agent_source)

    # Idempotent registration. Mirrors
    # :func:`omnigent.inner.cli._omnigent_register_yaml_bundle` —
    # see designs/RUN_OMNIGENT_SESSION_RESUMPTION.md. Reusing the
    # existing ``agent_id`` (rather than delete + recreate)
    # is load-bearing for ``--continue``: deleting the old
    # row cascades through the ``tasks`` FK
    # (``ondelete=CASCADE`` in
    # :class:`omnigent.db.db_models.SqlTask`), wiping every
    # prior task — which makes the next ``--continue``
    # filter by ``agent_id`` return zero conversations and
    # exit ``"No prior conversation for agent ..."``. Update
    # the bundle in place and only refresh
    # ``bundle_location`` when the content hash actually
    # changed so the row stays stable across no-op restarts.
    bundle_hash = hashlib.sha256(bundle_bytes).hexdigest()
    existing = agent_store.get_by_name(spec.name)
    if existing is not None:
        new_loc = f"{existing.id}/{bundle_hash}"
        # Sha-segment compare: legacy rows keep an ``ag_``-prefixed left
        # segment (physical artifact key); only the sha encodes content.
        if existing.bundle_location.rsplit("/", 1)[-1] != bundle_hash:
            artifact_store.put(new_loc, bundle_bytes)
            agent_store.update(existing.id, bundle_location=new_loc)
            # Swap the cache's extracted bundle in lockstep. Without
            # this, ``AgentCache.load`` will hit Tier 2 (disk —
            # ``cache_dir/<agent_id>/``) on the next request and
            # return the OLD spec, even though the artifact store
            # and the DB row both point at the new bundle.
            # Mirrors what the HTTP PUT /agents/{id} route does at
            # ``omnigent/server/routes/agents.py:248``.
            # ``--agent`` registers operator-authored template agents,
            # so ${VAR} may expand against the server env here.
            agent_cache.replace(existing.id, new_loc, bundle_bytes, expand_env=True)
        click.echo(f"  agent: {spec.name} (from {agent_source})")
        return cast(str, existing.id)

    agent_id = generate_agent_id()
    loc = f"{agent_id}/{bundle_hash}"
    artifact_store.put(loc, bundle_bytes)
    agent_store.create(
        agent_id=agent_id,
        name=spec.name,
        bundle_location=loc,
        description=spec.description,
    )
    click.echo(f"  agent: {spec.name} (from {agent_source})")
    return agent_id


def _validate_agent_policy_functions(  # type: ignore[explicit-any]  # spec typed Any to avoid import cycle
    spec: Any,
    agent_source: Path,
) -> None:
    """
    Resolve every guardrail function-policy path in *spec* from
    ``sys.path``, raising loudly on the first one that can't be.

    Walks the root spec and all sub-agents. For each function policy
    it resolves ``function.path`` with the same importer the runtime
    uses at evaluation time (``_resolve_dotted_path``). The callable
    must be installed in the CLI environment as well as the runtime. The
    factory (if any) is not invoked; this checks import + attribute
    lookup only.

    :param spec: The loaded :class:`~omnigent.spec.types.AgentSpec`.
    :param agent_source: The ``--agent`` source, for the error text.
    :raises click.ClickException: On the first policy whose function
        path cannot be resolved; names the agent, policy, and path.
    """
    from omnigent.policies.function import _resolve_dotted_path
    from omnigent.spec.types import FunctionPolicySpec

    stack = [spec]
    while stack:
        current = stack.pop()
        stack.extend(current.sub_agents or [])
        guardrails = current.guardrails
        if guardrails is None or not guardrails.policies:
            continue
        for policy in guardrails.policies:
            if not isinstance(policy, FunctionPolicySpec) or policy.function is None:
                continue
            path = policy.function.path
            try:
                _resolve_dotted_path(path)
            except Exception as exc:
                raise click.ClickException(
                    f"--agent {agent_source}: agent {current.name!r} policy "
                    f"{policy.name!r} references function {path!r}, which "
                    f"cannot be resolved from sys.path "
                    f"({type(exc).__name__}: {exc}). Install the trusted callable "
                    f"package in both the Omnigent CLI and server/runtime environments, "
                    f"or correct the policy path. CLI preflight does not import "
                    f"modules from the workspace directory.",
                ) from exc


def _print_version_callback(ctx: click.Context, _param: click.Parameter, value: bool) -> None:
    """Click callback that lazily renders the version line and exits.

    We deliberately do NOT use ``@click.version_option(version=...)``
    here: that decorator evaluates its ``version`` argument at module
    import time, which would call ``format_version()`` — and through
    it ``_read_build_info()`` — during ``omnigent.cli`` import. The
    successful sub-import would then set ``omnigent._build_info`` as
    an attribute on the ``omnigent`` package object. Once that
    attribute exists, ``from omnigent import _build_info`` short-
    circuits *before* consulting ``sys.modules``, defeating the
    test-suite's ``sys.modules[...] = None`` blocker and making most
    update_check tests pick up live values from disk.

    Doing the work in a callback keeps the import side-effect-free:
    ``format_version`` runs only when the user actually passes
    ``--version`` on the command line.
    """
    if not value or ctx.resilient_parsing:
        return
    from omnigent.update_check import format_version

    click.echo(format_version())
    ctx.exit()


# Visible top-level subcommands that launch an agent harness (or a
# bundled agent). Grouped under their own "Harnesses" heading in
# ``omnigent --help`` so the long harness roster doesn't drown out the
# management commands. Keep in sync with the harness launch commands
# decorated below.
_HARNESS_COMMANDS: frozenset[str] = frozenset(
    {
        "agy",
        "antigravity",
        "claude",
        "codex",
        "copilot",
        "cursor",
        "debby",
        "devin",
        "goose",
        "hermes",
        "kimi",
        "kiro",
        "opencode",
        "pi",
        "polly",
        "qwen",
    }
)


# Brand accent (Otto's magenta-pink, ``ui.ACCENT`` / ``#F43BA6``) as an
# RGB triple for :func:`click.style` truecolor. Kept as a literal so
# help formatting stays import-light (no pull of the rich-backed ui
# module just to draw ``--help``).
_ACCENT_RGB = (244, 59, 166)

# Command names that are pure aliases of another command (the same Click
# object registered under a second name, e.g. ``update`` -> ``upgrade``).
# Kept runnable/registered but omitted from the ``--help`` listing so the
# alias isn't shown as a duplicate line.
_ALIAS_COMMANDS: frozenset[str] = frozenset({"update", "antigravity"})


@dataclass(frozen=True)
class _ExtrasGatedHarness:
    """A harness command whose SDK ships as an optional pip extra.

    :param label: Display name, e.g. ``"Copilot"``.
    :param sdk: SDK distribution name, e.g. ``"github-copilot-sdk"``.
    :param extra: The pip extra that installs it, e.g. ``"copilot"``.
    :param installed: Whether the SDK is importable (``find_spec``, no heavy import).
    """

    label: str
    sdk: str
    extra: str
    installed: Callable[[], bool]


def _extras_gated_harnesses() -> dict[str, _ExtrasGatedHarness]:
    """Harness commands gated on an optional SDK extra, by command name.

    The single roster behind :func:`_harness_extra_checks` (the ``--help``
    listing) and the missing-SDK message of :func:`_run_harness_shorthand`.
    """
    from omnigent.onboarding.copilot_auth import COPILOT_EXTRA, copilot_sdk_installed
    from omnigent.onboarding.cursor_auth import CURSOR_EXTRA, cursor_sdk_installed

    return {
        "copilot": _ExtrasGatedHarness(
            "Copilot", "github-copilot-sdk", COPILOT_EXTRA, copilot_sdk_installed
        ),
        "cursor": _ExtrasGatedHarness("Cursor", "cursor-sdk", CURSOR_EXTRA, cursor_sdk_installed),
    }


def _harness_extra_checks() -> dict[str, Callable[[], bool]]:
    """Map extras-gated harness commands to their SDK-installed predicate.

    Harnesses that ride an optional pip extra (lazily imported on first
    turn) are hidden from ``omnigent --help`` until the extra is
    importable, so the listing only advertises harnesses ready to launch.
    Commands absent from this map are always listed.
    """
    return {name: gated.installed for name, gated in _extras_gated_harnesses().items()}


def _cli_style(text: str, **style: object) -> str:
    """Colorize *text* for terminal output, honoring ``NO_COLOR``.

    Click's ``echo`` already strips ANSI when the sink is not a TTY, so
    this only needs to guard the explicit ``NO_COLOR`` opt-out; on an
    interactive terminal the styled string is emitted as-is.
    """
    if os.environ.get("NO_COLOR"):
        return text
    return click.style(text, **style)  # type: ignore[arg-type]


class _OmnigentCLI(click.Group):
    """Top-level group that prints the brand lockup above its help.

    The Otto + wordmark lockup is drawn on stderr (decoration) and is
    TTY-gated by :func:`omnigent.inner.ui.show_banner`, so ``omnigent
    --help`` shows the banner interactively while piped/CI help stays
    clean. Only the top-level group overrides help; subcommand help
    (``omnigent run --help``) is untouched.
    """

    def format_usage(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        """Render the usage line with an accent-colored ``Usage:`` prefix."""
        pieces = self.collect_usage_pieces(ctx)
        prefix = f"{_cli_style('Usage:', fg=_ACCENT_RGB, bold=True)} "
        formatter.write_usage(ctx.command_path, " ".join(pieces), prefix=prefix)

    def format_options(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        """Color the ``Options`` heading + flag names, then the commands."""
        opts = []
        for param in self.get_params(ctx):
            rv = param.get_help_record(ctx)
            if rv is not None:
                opts.append((_cli_style(rv[0], fg="green"), rv[1]))
        if opts:
            with formatter.section(_cli_style("Options", fg=_ACCENT_RGB, bold=True)):
                formatter.write_dl(opts)
        self.format_commands(ctx, formatter)

    def format_commands(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        """List commands under two headings: Harnesses and Commands.

        Mirrors Click's default ``format_commands`` (skipping hidden
        commands, sharing one column width) but splits the visible
        subcommands into the harness launchers and everything else, and
        tints each section: harness names in the brand accent, the rest
        in cyan.
        """
        harness_rows: list[tuple[str, click.Command]] = []
        other_rows: list[tuple[str, click.Command]] = []
        any_hidden = False
        extra_checks = _harness_extra_checks()
        for subcommand in self.list_commands(ctx):
            cmd = self.get_command(ctx, subcommand)
            if cmd is None or cmd.hidden:
                continue
            # Skip pure aliases (e.g. ``update`` -> ``upgrade``) so the
            # listing doesn't show a duplicate line; still runnable.
            if subcommand in _ALIAS_COMMANDS:
                continue
            if subcommand in _HARNESS_COMMANDS:
                # Hide extras-gated harnesses whose SDK isn't installed;
                # they remain runnable (running them offers the install).
                check = extra_checks.get(subcommand)
                if check is not None and not check():
                    any_hidden = True
                    continue
                harness_rows.append((subcommand, cmd))
            else:
                other_rows.append((subcommand, cmd))

        all_names = [name for name, _ in (*harness_rows, *other_rows)]
        if not all_names:
            return
        # Share one help column across both sections so their
        # descriptions line up. Width is measured on the plain names —
        # ANSI styling is added afterward and is stripped by Click's
        # ``term_len`` when it computes alignment.
        limit = formatter.width - 6 - max(len(name) for name in all_names)

        def _emit(title: str, rows: list[tuple[str, click.Command]], name_fg: object) -> None:
            if not rows:
                return
            with formatter.section(_cli_style(title, fg=_ACCENT_RGB, bold=True)):
                formatter.write_dl(
                    [
                        (_cli_style(name, fg=name_fg), cmd.get_short_help_str(limit))
                        for name, cmd in rows
                    ]
                )

        _emit("Harnesses", harness_rows, _ACCENT_RGB)
        if any_hidden:
            formatter.write_paragraph()
            formatter.write_text(
                _cli_style(
                    f"Some harnesses need an optional extra — run `{cli_invocation()} setup` "
                    "to enable them.",
                    dim=True,
                )
            )
        _emit("Commands", other_rows, "cyan")

    def format_help(self, ctx: click.Context, formatter: click.HelpFormatter) -> None:
        from omnigent.inner import ui

        if ui.show_banner():
            from omnigent.version import VERSION

            epilogue = [("Get started", "omnigent setup")]
            if VERSION:
                epilogue.insert(0, ("Version", VERSION))
            ui.print_landing(tagline="all your agents, one cli", epilogue=epilogue)
        super().format_help(ctx, formatter)


def _set_debug_logging(
    _ctx: click.Context,
    _param: click.Parameter,
    value: bool,
) -> bool:
    if value:
        os.environ[LOG_LEVEL_ENV_VAR] = "DEBUG"
    return value


def _set_log_to_stderr(
    _ctx: click.Context,
    _param: click.Parameter,
    value: bool,
) -> bool:
    if value:
        os.environ[LOG_TO_STDERR_ENV_VAR] = "1"
    return value


def _finish_cli_profile(profiler: Any, output_path: Path) -> None:  # type: ignore[explicit-any]
    """Stop a requested cProfile run and render a focused bottleneck summary."""
    import pstats

    profiler.disable()
    profiler.dump_stats(output_path)
    stats = pstats.Stats(profiler)
    stats_state = vars(stats)
    raw_stats = cast(
        dict[tuple[str, int, str], tuple[int, int, float, float, object]],
        stats_state["stats"],
    )
    total_time = float(stats_state["total_tt"])
    total_calls = int(stats_state["total_calls"])
    primitive_calls = int(stats_state["prim_calls"])
    package_root = Path(__file__).resolve().parent
    source_root = package_root.parent

    # (filename, line, function, primitive calls, total calls, self, cumulative)
    rows = [(*key, cc, nc, tt, ct) for key, (cc, nc, tt, ct, _) in raw_stats.items()]

    def _location(filename: str, line: int, function: str) -> str:
        path = Path(filename).resolve()
        try:
            display = str(path.relative_to(source_root))
        except ValueError:
            display = path.name
        return f"{display}:{line}({function})"

    def _duration(seconds: float) -> str:
        if seconds < 0.01:
            return f"{seconds * 1_000:.2f} ms"
        if seconds < 1:
            return f"{seconds * 1_000:.1f} ms"
        return f"{seconds:.3f} s"

    def _print_rows(
        title: str,
        selected: list[tuple[str, int, str, int, int, float, float]],
    ) -> None:
        click.echo(f"\n{title}", err=True)
        click.echo(f"  {'self':>9}  {'cumulative':>10}  {'calls':>9}  function", err=True)
        for filename, line, function, primitive, calls, self_time, cumulative in selected[:10]:
            call_count = str(calls) if calls == primitive else f"{calls}/{primitive}"
            click.echo(
                f"  {_duration(self_time):>9}  {_duration(cumulative):>10}  "
                f"{call_count:>9}  {_location(filename, line, function)}",
                err=True,
            )

    omnigent_rows = [
        row for row in rows if Path(row[0]).resolve().is_relative_to(package_root) and row[6] > 0
    ]
    omnigent_rows.sort(key=lambda row: row[6], reverse=True)
    self_time_rows = [row for row in omnigent_rows if row[5] > 0]
    self_time_rows.sort(key=lambda row: row[5], reverse=True)

    click.echo(
        f"\nCLI profile: {_duration(total_time)}, "
        f"{total_calls:,} calls ({primitive_calls:,} primitive)",
        err=True,
    )
    _print_rows("Top Omnigent call paths", omnigent_rows)
    _print_rows("Top Omnigent functions by self time", self_time_rows)
    click.echo(f"\nFull profile data: {output_path}", err=True)


def _start_cli_profile(
    ctx: click.Context,
    _param: click.Parameter,
    value: bool,
) -> bool:
    """Start cProfile early and finish it after the selected command exits."""
    if not value:
        return value

    import cProfile

    timestamp = time.strftime("%Y%m%d-%H%M%S")
    microseconds = time.time_ns() // 1_000 % 1_000_000
    profile_dir = data_dir() / "profiles"
    profile_dir.mkdir(parents=True, exist_ok=True)
    output_path = profile_dir / (f"omnigent-cli-{timestamp}-{microseconds:06d}-{os.getpid()}.prof")
    profiler = cProfile.Profile()
    profiler.enable()
    ctx.call_on_close(lambda: _finish_cli_profile(profiler, output_path))
    # Click closes callbacks last-in-first-out, so measurement stops before
    # rendering the summary above.
    ctx.call_on_close(profiler.disable)
    return value


def _extract_global_logging_flags(argv: list[str]) -> tuple[list[str], bool, bool]:
    """Remove global logging flags before run-shorthand rewriting."""
    debug_logging = False
    log_to_stderr = False
    remaining: list[str] = []
    passthrough = False
    for token in argv:
        if token == "--":
            passthrough = True
            remaining.append(token)
        elif not passthrough and token == "--debug":
            debug_logging = True
        elif not passthrough and token == "--log-to-stderr":
            log_to_stderr = True
        else:
            remaining.append(token)
    return remaining, debug_logging, log_to_stderr


@click.group(cls=_OmnigentCLI)
@click.option(
    "--profiling",
    is_flag=True,
    is_eager=True,
    expose_value=False,
    callback=_start_cli_profile,
    help=(
        "Profile CLI execution, print a summary, and write a timestamped .prof file. "
        "Place before COMMAND."
    ),
)
@click.option(
    "--debug",
    "debug_logging",
    is_flag=True,
    is_eager=True,
    expose_value=False,
    callback=_set_debug_logging,
    help="Enable verbose DEBUG logging for Omnigent processes.",
)
@click.option(
    "--log-to-stderr",
    is_flag=True,
    is_eager=True,
    expose_value=False,
    callback=_set_log_to_stderr,
    help="Mirror process logs to the terminal when stderr is interactive.",
)
@click.option(
    "--version",
    is_flag=True,
    callback=_print_version_callback,
    expose_value=False,
    is_eager=True,
    help="Show the version and exit.",
)
def cli() -> None:
    """Omnigent CLI.

    \b
    Exit codes, besides 0 for success and 1 for an error:
      75  Rate limited for longer than the command waits, or unavailable; retry later.
      77  An administrator has disabled execution for this account; don't retry.
    """


# Names of every subcommand the click group owns. Used by
# :func:`main` to reject the removed top-level ad-hoc chat path
# before click reports an opaque "no such command" error.
# Keep in sync with ``@cli.command()`` decorations below.
_CLICK_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "agent",
        "agy",
        "antigravity",
        "attach",
        "claude",
        "codex",
        "config",
        "copilot",
        "cursor",
        "debby",
        "debug",
        "devin",
        "diagnose",
        "doctor",
        "extensions",
        "goose",
        "hermes",
        "host",
        "host-service-entry",
        "import",
        "integration",
        "_internal",
        "kimi",
        "kiro",
        "lakebox",
        "login",
        "opencode",
        "pane-picker",
        "pane-split",
        "pi",
        "polly",
        "qwen",
        "resume",
        "run",
        "session",
        "sandbox",
        "server",
        "setup",
        "start",
        "stop",
        "uninstall",
        "update",
        "upgrade",
        "usage",
        "version",
    }
)


def _should_skip_update_check(argv: list[str]) -> bool:
    """Decide whether the update notice should be suppressed for *argv*.

    Skipped for help / version requests, internal TUI subcommands
    (``pane-split`` / ``pane-picker``, invoked by the terminal UI rather
    than the user), and ``upgrade`` (and its ``update`` alias) itself
    (pointing the user at ``omni upgrade`` while they are running it is
    noise).

    :param argv: CLI arguments without the program name, e.g.
        ``["run", "agent.yaml"]``.
    :returns: ``True`` when the update notice should not be shown.
    """
    if not argv:
        return True
    return argv[0] in {
        "--help",
        "-h",
        "--version",
        "version",
        "update",
        "upgrade",
        "pane-split",
        "pane-picker",
    }


def _warn_deprecated_harness_path_env_vars() -> None:
    """Print a terminal-visible deprecation notice for legacy ``HARNESS_*_PATH``.

    These were the documented per-harness binary override knobs; they're now
    replaced by ``OMNIGENT_<NAME>_PATH`` (one var per binary, ``-native`` suffix
    stripped). The legacy read still works but is slated for removal in
    v0.8.0. Surface the replacement at CLI startup so a user with a legacy var
    in their shell/systemd/CI sees it regardless of which harness they launch
    or whether the run is local or remote (the runner-side log warning only
    reaches users on local launches). Gated to interactive stderr to avoid
    noise in pipes/CI logs.
    """
    if not sys.stderr.isatty():
        return
    from omnigent.harness_startup_config import legacy_harness_path_env_vars_set

    for legacy, canonical in legacy_harness_path_env_vars_set():
        click.echo(
            f"omnigent: {legacy} is deprecated; set {canonical} instead. "
            f"{legacy} support will be removed in v0.8.0.",
            err=True,
        )


REQUIRE_WRAPPER_ENV = "OMNIGENT_REQUIRE_WRAPPER"
WRAPPER_BYPASS_ENV = "OMNIGENT_WRAPPER_BYPASS"


def _wrapper_guard_error(env: Mapping[str, str], prog: str) -> str | None:
    """Return the block message when a naked ``omni`` call is refused, else ``None``.

    A deployment that wraps the CLI (e.g. ``isaac omni``) sets
    ``OMNIGENT_REQUIRE_WRAPPER`` so direct calls are refused; the wrapper sets
    ``OMNIGENT_WRAPPER_BYPASS`` around its own invocation to pass through, and
    ``OMNIGENT_WRAPPER_COMMAND`` names the command to suggest instead.
    """
    if not env_truthy(env.get(REQUIRE_WRAPPER_ENV)):
        return None
    if env_truthy(env.get(WRAPPER_BYPASS_ENV)):
        return None
    redirect = (env.get(WRAPPER_COMMAND_ENV) or "").strip()
    if redirect:
        detail = f"Use `{redirect}` instead, or set {WRAPPER_BYPASS_ENV}=1 to run it directly."
    else:
        detail = f"Set {WRAPPER_BYPASS_ENV}=1 to run it directly."
    return f"Error: running `{prog}` directly is disabled in this environment.\n{detail}"


def _enforce_wrapper_guard() -> None:
    """Exit early when a naked ``omni``/``omnigent`` call is blocked by an operator."""
    # argv[0] is the console-script name (``omni``/``omnigent``); ``python -m
    # omnigent`` reports ``__main__.py``, so fall back to the canonical name.
    prog = os.path.basename(sys.argv[0])
    if not prog or prog == "__main__.py":
        prog = "omnigent"
    message = _wrapper_guard_error(os.environ, prog)
    if message is not None:
        click.echo(message, err=True)
        raise SystemExit(2)


def _client_identity_headers() -> dict[str, str]:
    """Return the User-Agent naming this CLI, for ad-hoc requests to the server."""
    from omnigent.telemetry.request_headers import client_identity_headers

    return client_identity_headers()


@capture_cli_entry
def main() -> None:
    """
    Console-script entry point for ``omnigent``.

    Dispatches to the click CLI for subcommands like ``run``,
    ``attach``, and ``server``. The removed top-level ad-hoc chat
    shape (``omnigent [--flags] [prompt]``) is rejected here so it
    cannot fall back to the legacy in-process runner path.

    Sets up the always-on CLI diagnostics log before Click dispatch
    so unhandled exceptions are captured even when the user didn't
    enable ``--log`` or ``--debug-events``.
    """
    # Friendly crash handler: replaces Python's raw traceback with a
    # calm, branded crash screen + a one-tap path to file a GitHub issue
    # (browser opens the repo's pre-filled bug-report template with the
    # traceback, version, and OS in the Description field).
    # Installed first so crashes anywhere below — argv shorthands, Click
    # dispatch, imports — are all caught. See omnigent/crash_handler.py.
    from omnigent.crash_handler import install_crash_handler

    install_crash_handler(app_name="omnigent", repo="omnigent-ai/omnigent")

    # Overrides a component inherited from a runner, e.g. in an Omnigent terminal.
    from omnigent.telemetry.request_headers import set_client_component

    set_client_component("cli")

    # Operators can force all use through a wrapper (e.g. `isaac omni`) by
    # setting OMNIGENT_REQUIRE_WRAPPER; the wrapper sets OMNIGENT_WRAPPER_BYPASS
    # to pass through. Refuse naked calls before any work happens.
    _enforce_wrapper_guard()

    # Legacy-codepage stdio (Windows ANSI, C locale, PYTHONIOENCODING)
    # can't encode the CLI's glyphs; harden the streams before any command
    # renders so the write degrades instead of aborting.
    ensure_stdio_survives_unencodable_output()

    # Relocate pre-rename ~/.omniagents state before anything reads ~/.omnigent
    # (update-check cache, diagnostics logs, config). No-op once migrated.
    _migrate_legacy_state_dir()

    argv, debug_logging, log_to_stderr = _extract_global_logging_flags(sys.argv[1:])
    if debug_logging:
        os.environ[LOG_LEVEL_ENV_VAR] = "DEBUG"
    if log_to_stderr:
        os.environ[LOG_TO_STDERR_ENV_VAR] = "1"

    # Bare ``omnigent`` with no args behaves like ``omnigent start`` on an
    # interactive terminal: bring up the local server / host in the background
    # and return, rather than dropping into an agent REPL. In a non-interactive
    # context (pipe, CI, no TTY) fall back to ``--help`` so we never block on a
    # sign-in prompt. Use ``omnigent run`` to launch the default agent.
    if not argv:
        argv = ["start"] if sys.stdin.isatty() else ["--help"]

    # Shorthand: ``omnigent --harness claude [opts]`` →
    # ``run --harness claude [opts]``. Click group-level options are
    # intentionally tiny (currently only help/version); runner flags live on
    # ``run``. Treat a leading non-top-level flag as bare-run shorthand so
    # users can type the natural no-AGENT launcher form.
    if (
        argv
        and argv[0].startswith("-")
        and argv[0]
        not in {
            "--help",
            "-h",
            "--version",
            "--profiling",
        }
    ):
        argv = ["run", *argv]

    # Shorthand: ``omnigent myagent.yaml [opts]`` → ``run myagent.yaml [opts]``.
    # Allows ``omnigent`` to act as a transparent alias for ``omnigent run``
    # when the first positional argument is an agent path.
    if _is_run_shorthand(argv):
        argv = ["run", *argv]

    if argv and _is_server_url(argv[0]):
        click.echo(
            "Error: server URLs must be passed with --server. "
            f"Use `{cli_invocation()} run --server {argv[0]}`.",
            err=True,
        )
        raise SystemExit(2)

    if _is_removed_ad_hoc_invocation(argv):
        click.echo(
            "Error: top-level ad-hoc chat was removed. Use "
            f"`{cli_invocation()} run <agent.yaml>` or "
            f"`{cli_invocation()} run --harness <harness>`.",
            err=True,
        )
        raise SystemExit(2)

    # Always-on diagnostics — captures exceptions, lifecycle events,
    # and warnings to ~/.omnigent/logs/cli/cli-*.log even when --log
    # (conversation JSON) and --debug-events (SSE tape) are off.
    # Skip for pure help/version so quick invocations don't create
    # log litter.
    if argv[0] in {"--help", "-h", "--version"}:
        cli(args=argv)
        return

    _maybe_fast_backfill_install_ledger(argv)

    from omnigent.cli_diagnostics import (
        log_cli_error_hint,
        log_cli_exception,
        print_stale_host_hint,
        setup_cli_logging,
        suppresses_recovery_hint,
    )

    setup_cli_logging(argv)

    # Do not recommend the off-switch when it is already running. Commands
    # unrelated to runner startup are excluded to avoid a misleading hint.
    suggest_stale_host_recovery = argv[0] not in {
        "integration",
        "setup",
        "stop",
        "update",
        "upgrade",
    }

    # Lightweight update notice: only on an interactive terminal and only
    # for user-facing commands. Reads a cached "latest PyPI version" and
    # prints at most once per release (the network refresh runs detached,
    # off the hot path). Never blocks; any failure is swallowed inside.
    if not _should_skip_update_check(argv) and sys.stderr.isatty():
        from omnigent.update_check import maybe_show_update_notice

        maybe_show_update_notice()

    # Terminal-visible deprecation notice for legacy ``HARNESS_*_PATH`` env
    # vars (now ``OMNIGENT_<NAME>_PATH``). Same gating as the update notice so
    # help/version/upgrade invocations stay quiet. The runner-side log warning
    # only reaches users on local launches; this reaches the terminal for every
    # interactive invocation regardless of local-vs-remote.
    if not _should_skip_update_check(argv):
        _warn_deprecated_harness_path_env_vars()

    try:
        cli(args=argv, standalone_mode=False)
    except click.ClickException as exc:
        from omnigent.server_rejection import rejection_of

        log_cli_exception(exc, prefix="Click CLI error")
        exc.show()
        # A rate limit or ban is the server's answer, not a stale host.
        rejection = rejection_of(exc)
        # Withhold the stale-host hint for failures `omnigent stop` cannot
        # fix — a crashed background server (LocalServerStartupError) or a
        # missing dependency — whose real cause is already surfaced above.
        if suggest_stale_host_recovery and rejection is None and not suppresses_recovery_hint(exc):
            print_stale_host_hint()
        raise SystemExit(exc.exit_code if rejection is None else rejection.exit_code) from exc
    except click.Abort as exc:
        # Ctrl+C / user cancel — no hint, the user knows what they did.
        log_cli_exception(exc, prefix="Aborted CLI")
        click.echo("Aborted!", err=True)
        raise SystemExit(1) from exc
    except Exception as exc:
        from omnigent.server_rejection import rejection_of, transport_failure_of

        rejection = rejection_of(exc) or transport_failure_of(exc)
        if rejection is not None:
            # The server rate-limited or banned this caller, or couldn't answer for a
            # moment: report it, not a crash.
            log_cli_exception(exc, prefix="Server rejected the CLI request")
            click.echo(f"Error: {rejection.message}", err=True)
            raise SystemExit(rejection.exit_code) from exc
        # Keep the diagnostics log line ("Details logged to …") — the
        # always-on CLI log has more context than this single crash — then
        # hand off to the friendly crash handler for the calm screen,
        # de-emphasized traceback, and the bug-filing prompt. We drop the
        # stale-host hint here: genuine crashes are not runner startup failures,
        # and recovery advice would contradict the crash screen's reassurance.
        # `handle_crash` renders the UX and we exit with code 1 (SystemExit
        # does NOT re-trigger sys.excepthook, so there's no double render).
        from omnigent.crash_handler import handle_crash

        log_cli_error_hint(exc)
        handle_crash(exc)
        raise SystemExit(1) from exc


def _is_run_shorthand(argv: list[str]) -> bool:
    """Return True when *argv* looks like ``omnigent <target> [opts]``
    where *target* is an agent YAML/directory rather than a subcommand.

    Used by :func:`main` to transparently redirect
    ``omnigent myagent.yaml --model m`` to
    ``omnigent run myagent.yaml --model m``.

    :param argv: CLI arguments without the program name, e.g.
        ``["myagent.yaml", "--model", "m"]``.
    :returns: ``True`` when the first positional argument looks like a
        run target (file path).
    """
    if not argv:
        return False
    first = argv[0]
    if first.startswith("-"):
        return False  # leading flag, not a positional target
    if first in _CLICK_SUBCOMMANDS:
        return False  # already a known subcommand
    if _is_server_url(first):
        return False
    # Accept paths ending with .yaml/.yml and explicit relative/absolute
    # paths. Server addresses are only accepted through ``--server``.
    return (
        first.endswith((".yaml", ".yml")) or first.startswith(("./", "../")) or (os.sep in first)
    )


def _is_server_url(value: str) -> bool:
    """Return whether *value* is a server URL.

    :param value: CLI argument value, e.g. ``"http://localhost:6767"``.
    :returns: ``True`` for ``http://`` or ``https://`` URLs.
    """
    return value.startswith(("http://", "https://"))


def _is_removed_ad_hoc_invocation(argv: list[str]) -> bool:
    """
    Decide whether *argv* targets the removed top-level ad-hoc chat.

    True when:
    - The first non-flag token isn't a known click subcommand and is
      a quoted multi-word prompt (e.g.
      ``omnigent "what does this repo do?"``) — the free-text shape
      the removed top-level ad-hoc chat accepted.

    False when the first non-flag token matches a known
    subcommand (``omnigent run ...``, ``omnigent attach ...``),
    when the user asks for top-level help/version
    (``omnigent --help``, ``omnigent --version``), or when the
    token is a single command-shaped word (e.g. ``omnigent blah``)
    — those stay on the click path so an unknown command produces
    click's standard "No such command" error rather than the ad-hoc
    removal notice.

    :param argv: Argv without the program name, e.g.
        ``sys.argv[1:]``.
    :returns: True for removed ad-hoc dispatch, False for click dispatch.
    """
    if not argv:
        return False
    # Top-level click flags (``--help`` / ``-h`` / ``--version``)
    # should go through click so the user sees the click group's
    # help listing subcommands, not the legacy argparse help.
    if argv[0] in {"--help", "-h", "--version"}:
        return False
    # A root profiling flag may precede an eager help/version flag or stand
    # alone. These are valid Click invocations, not removed ad-hoc chat.
    if all(token in {"--profiling", "--help", "-h", "--version"} for token in argv):
        return False
    # Skip leading flags to find the first positional. If all
    # tokens are flags (e.g. ``omnigent --system-prompt "..."``),
    # treat it as removed ad-hoc chat rather than handing it to click
    # as a top-level option.
    for token in argv:
        if token.startswith("-"):
            continue
        if token in _CLICK_SUBCOMMANDS:
            return False
        # A single command-shaped word (no whitespace) is an unknown
        # subcommand: hand it to click for its standard "No such
        # command" error. Only a quoted multi-word prompt matches the
        # removed top-level ad-hoc chat shape.
        return any(ch.isspace() for ch in token)
    return True


def _runner_loopback_host(host: str) -> str:
    """Return a loopback-safe host for local runner callbacks.

    :param host: Server bind host, e.g. ``"0.0.0.0"``.
    :returns: Hostname the local runner can call back, e.g.
        ``"127.0.0.1"``.
    """
    return "127.0.0.1" if host in {"0.0.0.0", "::", ""} else host


_HOST_PID_PATH = data_dir() / "host.pid"


# host.pid records the daemon PID + the "target" it serves: a normalized
# server URL for remote/explicit targets, or the literal marker ``"local"``
# for a daemon that owns a local Omnigent server. Daemon reuse is keyed on this
# target (real URLs never collide with the marker).
_LOCAL_DAEMON_MARKER = "local"

# ``--server`` values that mean "run against a local server" rather than naming a
# remote one. ``""`` is the historical spelling; ``"local"`` is the readable alias
# and matches ``_LOCAL_DAEMON_MARKER`` above, the marker local mode already
# records in host.pid. Neither can be a real target: an empty value has no host,
# and a bare ``local`` would normalize to the unroutable ``https://local``.
_LOCAL_SERVER_ALIASES = frozenset({"", _LOCAL_DAEMON_MARKER})


def _is_local_server_request(server: str | None) -> bool:
    """
    Whether a ``--server`` value asks for a local server.

    :param server: Raw ``--server`` value, e.g. ``""``, ``"local"``, or
        ``"https://example.databricksapps.com"``. ``None`` (flag absent) is
        not a request — it leaves the config default free to apply.
    :returns: ``True`` for a local-server alias, else ``False``.
    """
    if server is None:
        return False
    return server.strip().casefold() in _LOCAL_SERVER_ALIASES


@dataclass(frozen=True)
class _HostHttpResult:
    """
    Decoded Omnigent management HTTP response.

    :param status_code: HTTP status code, e.g. ``200``. ``0`` means no
        HTTP response was received because the request failed locally.
    :param body: Decoded JSON object or response text, e.g.
        ``{"data": []}`` or ``"not found"``.
    :param unreachable: ``True`` when the request failed because nothing
        answered at a loopback address (connection refused against the local
        server), as opposed to a slow or erroring server or a transient
        failure against a remote one.
    :param rejection: The server's rate limit or administrator ban, if it
        answered with one.
    """

    status_code: int
    body: _HostJsonObject | str
    unreachable: bool = False
    rejection: ServerRejection | None = None


@dataclass(frozen=True)
class _HostSessionsTableWidths:
    """
    Column widths for one host status sessions table.

    :param session_id: Width for the ``Session ID`` column, e.g. ``41``.
    :param runner_id: Width for the ``Runner ID`` column, e.g. ``44``.
    :param title: Width for the ``Title`` column, e.g. ``28``.
    :param workspace: Optional width for ``Workspace``, e.g. ``48``.
        ``None`` means the terminal is too narrow to show it.
    """

    session_id: int
    runner_id: int
    title: int
    workspace: int | None


@dataclass(frozen=True)
class _DaemonSessionsResult:
    """
    Sessions fetched for one daemon target.

    :param base_url: Omnigent server base URL, e.g.
        ``"https://example.databricksapps.com"``. ``None`` when a
        local daemon's server cannot be discovered.
    :param sessions: Session rows owned by the daemon host id.
    :param error: Human-readable error text, or ``None`` on success.
    :param unreachable: ``True`` when the error means the server is not
        answering at all (dead or gone), not merely slow or erroring.
    """

    base_url: str | None
    sessions: list[_HostSessionRow]
    error: str | None
    unreachable: bool = False


@dataclass(frozen=True)
class _SessionsPageResult:
    """
    Decoded sessions page.

    :param sessions: Session rows returned by the page.
    :param last_id: Last session id in the page, e.g. ``"conv_abc123"``.
    :param has_more: Whether another page should be fetched.
    :param error: Human-readable error text, or ``None`` on success.
    :param unreachable: ``True`` when the page fetch failed because the
        server is not answering at all.
    """

    sessions: list[_HostSessionRow]
    last_id: str | None
    has_more: bool
    error: str | None
    unreachable: bool = False


@dataclass(frozen=True)
class _SessionPagesResult:
    """
    Accumulated sessions from a paginated query.

    :param sessions: Session rows across all fetched pages.
    :param error: Human-readable error text, or ``None`` on success.
    :param unreachable: ``True`` when the query failed because the server
        is not answering at all.
    """

    sessions: list[_HostSessionRow]
    error: str | None
    unreachable: bool = False


@dataclass(frozen=True)
class _SpawnedDaemonProcess:
    """
    Background host daemon process metadata.

    :param pid: Spawned process id, e.g. ``4242``.
    :param log_path: Daemon log path, e.g.
        ``"/Users/me/.omnigent/logs/host/host-abc.log"``.
    :param process: Child process handle when this invocation spawned it.
    """

    pid: int
    log_path: str
    process: subprocess.Popen[bytes] | None = None


def _selected_org_id(server_url: str | None) -> str | None:
    """Return the workspace selected for a workspace-hosted *server_url*, else ``None``.

    Only the workspace API mount fronts several workspaces; an app or other server
    keeps its URL-only key even when a login stored an org for it.
    """
    from omnigent.util.server_url import is_workspace_hosted_url

    if not server_url or not is_workspace_hosted_url(server_url):
        return None
    from omnigent.cli_auth import load_databricks_org_id

    # The pin and login match the URL as given; a record target may be an old
    # spelling, which only its canonical form finds. Both the registry key and the
    # daemon pin come from here, so they agree.
    return (
        ServerUrl(api_base=server_url).org_id
        or load_databricks_org_id(server_url)
        or load_databricks_org_id(_normalize_daemon_target_impl(server_url))
    )


def _normalize_daemon_target(server_url: str | None) -> str:
    """
    Normalize a daemon target key.

    :param server_url: Requested Omnigent server URL, e.g.
        ``"https://example.databricksapps.com/"``. ``None`` or empty
        string selects local mode.
    :returns: ``"local"`` for local mode, otherwise the URL without a
        trailing slash, plus ``?o=`` for the workspace selected for it.
    """
    return _normalize_daemon_target_impl(server_url, org_id=_selected_org_id(server_url))


def _host_databricks_org_pin(server_url: str | None) -> str | None:
    """Snapshot routing for a workspace host, including no selected org."""
    from omnigent.cli_auth import databricks_org_pin
    from omnigent.util.server_url import is_workspace_hosted_url

    if server_url and is_workspace_hosted_url(server_url):
        return databricks_org_pin(server_url, _selected_org_id(server_url))
    return None


def _daemon_binding_matches(record: _HostDaemonRecord, server_url: str) -> bool:
    """Compare immutable launch state, never a target re-read through login state."""
    desired = _host_databricks_org_pin(server_url)
    if desired is None or ServerUrl(api_base=desired).org_id is None:
        # Without a requested selector, an existing daemon for this URL or
        # proven workspace remains compatible. Check for a conflict once
        # authentication establishes which selector this launch needs.
        return True
    # Legacy daemons may record only their target or server-reported workspace.
    # Missing pin metadata alone must not interrupt their existing sessions.
    actual = record.org_pin
    if actual is None:
        selected = ServerUrl(api_base=record.target).org_id
        if selected is None:
            return (
                record.workspace_id is None
                or record.workspace_id == ServerUrl(api_base=desired).org_id
            )
        from omnigent.cli_auth import databricks_org_pin

        actual = databricks_org_pin(record.target, selected)
    return ServerUrl(api_base=actual).org_id == ServerUrl(api_base=desired).org_id


def _require_compatible_daemon(record: _HostDaemonRecord, server_url: str) -> None:
    """Refuse a conflicting binding without interrupting the running host."""
    if _daemon_binding_matches(record, server_url):
        return
    raise click.ClickException(
        "The running host has a different workspace binding. It was left running "
        "to preserve its sessions. When its work is finished, stop it with "
        f"`{_host_stop_command(record.server_url)}` and retry."
    )


def _daemon_host_status_probe(
    record: _HostDaemonRecord, *, timeout_s: float = 2.0
) -> _HostHttpResult | None:
    """
    Fetch the server's view of a daemon's host row.

    :param record: Daemon record to probe.
    :param timeout_s: Per-request HTTP timeout in seconds, e.g. ``2.0``.
    :returns: The HTTP result — status ``0`` means the request never got an
        HTTP answer and the body carries the transport failure — or ``None``
        when the record has no host id or no server URL to probe.
    """
    from omnigent.harnesses.claude_native.bridge import url_component

    host_id = record.host_id or _load_existing_host_id()
    if host_id is None:
        return None
    base_url = _daemon_base_url(record)
    if base_url is None:
        return None
    return _host_http_json(
        base_url=base_url,
        method="GET",
        path=f"/v1/hosts/{url_component(host_id)}",
        timeout_s=timeout_s,
        host_id=host_id,
    )


def _host_status_reports_online(result: _HostHttpResult | None) -> bool:
    """
    Report whether a host-row probe result says the host is online.

    :param result: Probe result from :func:`_daemon_host_status_probe`.
    :returns: ``True`` only on a 200 whose body reports ``"online"``.
    """
    if result is None or result.status_code != 200 or not isinstance(result.body, dict):
        return False
    return result.body.get("status") == "online"


def _host_status_reports_offline(result: _HostHttpResult | None) -> bool:
    """
    Report whether a host-row probe result is the server saying the host is offline.

    :param result: Probe result from :func:`_daemon_host_status_probe`.
    :returns: ``True`` on a 200 whose body reports ``"offline"``, or on the
        hosts route's own ``"host not found"`` 404 for a host that never
        registered. Transport failures, auth rejections, and other bodies (an
        unknown route's 404, an HTML error page) are not proof either way.
    """
    if result is None or not isinstance(result.body, dict):
        return False
    if result.status_code == 200:
        return result.body.get("status") == "offline"
    return result.status_code == 404 and result.body.get("detail") == "host not found"


def _daemon_host_online(record: _HostDaemonRecord, *, timeout_s: float = 2.0) -> bool:
    """
    Probe whether a daemon's host is currently online on its server.

    A daemon process being alive (PID check) does not mean its WebSocket
    tunnel to the Omnigent server is up: the server only reports the host
    ``online`` while a daemon holds an authenticated tunnel and has
    heartbeated within ``HOST_LIVENESS_TTL_S``. After a server restart,
    an ungraceful daemon death, or a flapping tunnel, the daemon can be a
    "zombie" — alive but not registered. This probe distinguishes the two
    so reuse can heal instead of polling a zombie until timeout.

    :param record: Daemon record to probe.
    :param timeout_s: Per-request HTTP timeout in seconds, e.g. ``2.0``.
    :returns: ``True`` only when the server reports the record's host id
        as ``"online"``; ``False`` if the host id is unknown, the server
        is unreachable, or the host reports offline.
    """
    return _host_status_reports_online(_daemon_host_status_probe(record, timeout_s=timeout_s))


def _daemon_registry_dir() -> Path:
    """
    Return the directory containing per-target daemon registry records.

    Tests patch :data:`_HOST_PID_PATH`, so derive the registry root from
    the pidfile's parent instead of capturing ``Path.home()`` separately.

    :returns: Registry directory path, e.g.
        ``Path("~/.omnigent/daemons")``.
    """
    return _daemon_registry_dir_for(_HOST_PID_PATH.parent)


def _daemon_record_path(target: str) -> Path:
    """
    Return the registry JSON path for *target*.

    :param target: Normalized daemon target, e.g.
        ``"https://example.databricksapps.com"`` or ``"local"``.
    :returns: JSON registry path for the target.
    """
    return _daemon_record_path_for(target, base_dir=_HOST_PID_PATH.parent)


def _record_from_json(raw: _HostJsonObject) -> _HostDaemonRecord | None:
    """
    Parse a daemon record from decoded JSON.

    :param raw: Decoded JSON object, e.g.
        ``{"pid": 4242, "target": "local", "mode": "local"}``.
    :returns: Parsed :class:`_HostDaemonRecord`, or ``None`` if the
        record is malformed.
    """
    from omnigent.host.daemon_lifecycle import record_from_json

    return record_from_json(raw)


def _read_daemon_record(path: Path) -> _HostDaemonRecord | None:
    """
    Read a daemon registry record from disk.

    :param path: JSON file path to read, e.g.
        ``Path("~/.omnigent/daemons/abc.json")``.
    :returns: Parsed daemon record, or ``None`` if unreadable or malformed.
    """
    from omnigent.host.daemon_lifecycle import read_daemon_record

    return read_daemon_record(path)


def _write_daemon_record(record: _HostDaemonRecord) -> None:
    """
    Persist a daemon registry record.

    :param record: Record to write, e.g. a local daemon record with
        ``target == "local"``.
    """
    _write_daemon_record_impl(record, base_dir=_HOST_PID_PATH.parent)


def _delete_daemon_record(record: _HostDaemonRecord) -> None:
    """
    Delete a daemon registry record if it exists.

    Removes the per-target JSON record, and also clears the legacy
    ``host.pid`` when it names the same target — otherwise a daemon tracked
    only by the legacy pidfile (no JSON record) leaves a phantom that
    reappears on every subsequent ``stop`` / ``host status``.

    :param record: Record whose target path should be removed.
    """
    with contextlib.suppress(OSError):
        _daemon_record_path(record.target).unlink()
    legacy = _read_host_pid_file()
    if legacy is not None and legacy[1] == record.target:
        with contextlib.suppress(OSError):
            _HOST_PID_PATH.unlink()


def _legacy_daemon_record() -> _HostDaemonRecord | None:
    """
    Build a daemon record from the legacy ``host.pid`` file.

    :returns: Legacy record, or ``None`` if the pidfile is absent or
        malformed.
    """
    existing = _read_host_pid_file()
    if existing is None:
        return None
    pid, target = existing
    mode = "local" if target == _LOCAL_DAEMON_MARKER else "server"
    return _HostDaemonRecord(
        pid=pid,
        target=target,
        mode=mode,
        server_url=None if mode == "local" else target,
        log_path=None,
        started_at=0,
        host_id=_load_existing_host_id(),
    )


def _list_daemon_records(*, include_legacy: bool = True) -> list[_HostDaemonRecord]:
    """
    List daemon registry records.

    :param include_legacy: When ``True``, include a synthetic record
        from ``host.pid`` if no JSON record exists for that target.
    :returns: Records ordered by ``started_at`` descending.
    """
    from omnigent.host.daemon_lifecycle import read_daemon_records

    records = {record.target: record for record in read_daemon_records(_HOST_PID_PATH.parent)}
    if include_legacy:
        legacy = _legacy_daemon_record()
        if legacy is not None and legacy.target not in records:
            records[legacy.target] = legacy
    return sorted(records.values(), key=lambda r: r.started_at, reverse=True)


def _find_daemon_record(target: str) -> _HostDaemonRecord | None:
    """
    Find a daemon record by target.

    :param target: Normalized daemon target, e.g. ``"local"``.
    :returns: Matching daemon record, including a pre-canonicalization record,
        or ``None``.
    """
    records = _list_daemon_records()
    for record in records:
        if record.target == target:
            return record
    for record in records:
        if _normalize_daemon_target(record.target) == target:
            return record
    return None


def _update_daemon_resolved_server_url(target: str, server_url: str) -> None:
    """
    Record the concrete Omnigent server URL served by a daemon target.

    :param target: Normalized target, e.g. ``"local"``.
    :param server_url: Concrete server URL, e.g.
        ``"http://127.0.0.1:8123"``.
    """
    record = _find_daemon_record(target)
    if record is None:
        return
    _write_daemon_record(
        _HostDaemonRecord(
            **{
                **asdict(record),
                "resolved_server_url": server_url.rstrip("/"),
            }
        )
    )


def _load_existing_host_id() -> str | None:
    """
    Load the existing local host id without creating one.

    :returns: Host id from config, e.g. ``"host_abc123"``, or ``None``.
    """
    from omnigent.host.identity import load_host_identity_if_present

    try:
        identity = load_host_identity_if_present()
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    return identity.host_id if identity is not None else None


def _daemon_tunnel_recovers(
    record: _HostDaemonRecord,
    *,
    grace_s: float = _DAEMON_RECONNECT_GRACE_S,
) -> bool:
    """
    Return whether a daemon's host tunnel is (or quickly becomes) online.

    Probes the host status immediately, then polls for up to *grace_s* to
    let a daemon mid-reconnect (after a transient tunnel drop) re-register
    before we judge it a zombie.

    :param record: Daemon record to probe.
    :param grace_s: Seconds to keep polling for recovery, e.g. ``5.0``.
    :returns: ``True`` if the host reports online within the grace window.
    """
    if _daemon_host_online(record):
        return True
    deadline = time.monotonic() + grace_s
    while time.monotonic() < deadline:
        time.sleep(0.5)
        if _daemon_host_online(record):
            return True
    return False


def _daemon_host_identity_changed(record: _HostDaemonRecord) -> bool:
    """
    Return whether a daemon record belongs to a different current host id.

    A live daemon can outlast edits to ``~/.omnigent/config.yaml``. Reusing
    that process leaves commands polling for the new host id while the daemon
    is still connected as the old host id, which can never succeed.

    :param record: Daemon record being considered for reuse.
    :returns: ``True`` when the record has a host id and the current config
        either has a different id or no id.
    """
    if record.host_id is None:
        return False
    current_host_id = _load_existing_host_id()
    return normalize_uuid(record.host_id) != normalize_uuid(current_host_id)


def _terminate_host_unit(record: _HostDaemonRecord, *, reason: str) -> None:
    """
    Tear down a daemon and, in local mode, the Omnigent server it owns.

    The ``--local`` daemon spawns its Omnigent server once and never respawns
    it, so a stale daemon and its server must be replaced as a unit:
    killing only the daemon would strand the server (and vice versa). This
    stops both so the caller can spawn a fresh, correctly-configured pair.

    :param record: Daemon record to tear down.
    :param reason: Human-readable reason surfaced to the user, e.g.
        ``"config changed (auth)"`` or ``"host tunnel is offline"``.
    :returns: None.
    """
    click.echo(
        f"Restarting host daemon for {_host_display_url(record.target)!r} ({reason}).", err=True
    )
    _record_daemon_stop_requested(record, reason=reason, force=True)
    # Best-effort: a daemon that refuses to die shouldn't hard-fail the
    # run — the fresh daemon's record overwrites this one regardless.
    with contextlib.suppress(click.ClickException):
        _terminate_daemon(record, force=True)
    if record.mode == "local":
        stop_local_omnigent_server()


@dataclass(frozen=True)
class _DaemonReuseDecision:
    """Outcome of evaluating whether an existing daemon can be reused.

    :param reuse: ``True`` when the existing daemon is live, config-matching,
        and tunnel-healthy, so the caller should NOT spawn a new one.
    :param config_changed: ``True`` when the existing daemon was torn down
        specifically because its config signature no longer matches this
        invocation (e.g. the user flipped ``OMNIGENT_AUTH_ENABLED``).
        Distinct from a transparent tunnel-health heal — only a config
        change forces the caller to ask the user to re-run, because the
        server was restarted into a different auth posture mid-command.
    """

    reuse: bool
    config_changed: bool


def _daemon_owner_is_live(record: _HostDaemonRecord) -> bool:
    """Whether the daemon that wrote *record* is still alive.

    A held record flock is a definitive live owner (the kernel drops it on
    death), so it is the fast positive signal. When the lock is free or can't
    be probed (no ``fcntl``, unreadable), fall back to whether the PID is
    alive and still names the recorded daemon (see
    :func:`_pid_is_recorded_daemon`) — so a daemon still mid-startup (hasn't
    grabbed the lock yet) is not reaped, while a pid recycled to an unrelated
    process is. Reaping therefore requires a free lock and a dead-or-foreign
    PID.

    :param record: Existing daemon record whose original target identifies the
        lock path held by its owner.
    :returns: ``True`` if the daemon should be treated as alive.
    """
    if _record_flock_is_held(_daemon_record_path(record.target)) is True:
        return True
    return _pid_is_recorded_daemon(record)


def _reuse_existing_daemon_record(target: str) -> _DaemonReuseDecision:
    """
    Decide whether an existing daemon for *target* can be reused.

    Liveness is judged by the record's flock, falling back to a PID check (see
    :func:`_daemon_owner_is_live`). Reuse requires more than a live owner: a
    daemon whose process is alive
    but whose server tunnel is down (server restart, ungraceful death,
    flapping tunnel) is a zombie — the host reads ``offline`` and the
    caller would poll until timeout. And a daemon spawned under a
    different server config (e.g. the user flipped
    ``OMNIGENT_AUTH_ENABLED``) would silently keep its old auth
    mode. In both cases we tear the unit down here and return
    ``reuse=False`` so the caller spawns a fresh one — flagging
    ``config_changed`` for the auth-drift case so the caller can ask the
    user to re-run against the freshly-restarted server.

    Self-healing is limited to daemons this CLI spawned in the background
    (they carry a ``log_path``). Foreground ``host`` daemons
    (``log_path is None``) and legacy records (``config_sig is None``) are
    never silently killed — we don't tear down an interactive process or
    one whose config we can't verify.

    :param target: Normalized daemon target, e.g. ``"local"``.
    :returns: A :class:`_DaemonReuseDecision`.
    """
    existing = _find_daemon_record(target)
    if existing is None:
        return _DaemonReuseDecision(reuse=False, config_changed=False)
    if not _daemon_owner_is_live(existing):
        _delete_daemon_record(existing)
        return _DaemonReuseDecision(reuse=False, config_changed=False)

    background = existing.log_path is not None
    if background and _daemon_host_identity_changed(existing):
        _terminate_host_unit(existing, reason="host identity changed")
        return _DaemonReuseDecision(reuse=False, config_changed=False)

    if target != _LOCAL_DAEMON_MARKER:
        _require_compatible_daemon(existing, target)
        # Remote / explicit ``--server`` mode: the daemon connects to a server
        # we don't own and can't restart, so the config-signature / heal /
        # "re-run" semantics below don't apply (auth posture is the remote's
        # concern; its own reconnect loop covers transient tunnel drops). Keep
        # the original PID-liveness reuse so a live daemon for the URL is
        # reused as-is.
        return _DaemonReuseDecision(reuse=True, config_changed=False)

    if not background:
        # Foreground host / legacy host.pid: keep prior behavior — a
        # live PID is reused as-is (don't kill the user's interactive
        # process or guess at an unstamped config).
        return _DaemonReuseDecision(reuse=True, config_changed=False)

    # Config drift → the running server has the wrong auth source.
    desired_sig = server_config_signature()
    if existing.config_sig is not None and existing.config_sig != desired_sig:
        _terminate_host_unit(existing, reason="config changed (auth)")
        return _DaemonReuseDecision(reuse=False, config_changed=True)

    # Tunnel health → don't reuse a zombie. Skip very young daemons (a
    # concurrent invocation may have just spawned one still connecting). This
    # is a transparent heal, NOT a config change — the caller continues.
    age_s = time.time() - existing.started_at
    if age_s >= _DAEMON_REUSE_MIN_AGE_S and not _daemon_tunnel_recovers(existing):
        _terminate_host_unit(existing, reason="host tunnel is offline")
        return _DaemonReuseDecision(reuse=False, config_changed=False)
    return _DaemonReuseDecision(reuse=True, config_changed=False)


def _same_workspace_daemon(
    server_url: str | None,
    *,
    host_id: str | None = None,
    workspace_id: str | None = None,
    probe: Callable[..., str | None] | None = None,
) -> _HostDaemonRecord | None:
    """
    Find the live daemon that already hosts this machine on *server_url*'s workspace.

    Another URL for the same workspace counts as the same server: a second
    daemon with this host id would evict the first one's tunnel and back.

    :param server_url: Requested server URL, e.g.
        ``"https://example.databricks.com/api/2.0/omnigent"``. ``None`` or
        empty (local mode) never matches.
    :param host_id: Host id the caller would advertise; defaults to the local
        host identity.
    :param workspace_id: *server_url*'s workspace id when already resolved,
        e.g. ``"123"``.
    :param probe: Server lookup for unknown workspace ids; defaults to
        :func:`omnigent.host.daemon_lifecycle.probe_workspace_id`.
    :returns: The live daemon's record, or ``None``.
    """
    if not server_url:
        return None
    from omnigent.host.daemon_lifecycle import probe_workspace_id

    return _find_same_workspace_daemon(
        _list_daemon_records(),
        server_url=server_url,
        host_id=host_id if host_id is not None else _load_existing_host_id(),
        is_live=_daemon_owner_is_live,
        workspace_id=workspace_id,
        probe=probe or probe_workspace_id,
    )


def _record_probed_through(record: _HostDaemonRecord, server_url: str) -> _HostDaemonRecord:
    """
    Copy *record* so host-status probes go through *server_url* instead.

    Another URL for the same workspace reaches the same host row, and its
    credentials may work where the daemon's own no longer do.

    :param record: Daemon record to probe, e.g. one on the workspace host.
    :param server_url: Server URL to probe through, e.g.
        ``"https://example.databricks.com/api/2.0/omnigent"``.
    :returns: The copied record, targeting *server_url*.
    """
    target = _normalize_daemon_target(server_url)
    return replace(record, target=target, server_url=_daemon_target_server_url(target))


def _same_workspace_daemon_offline_reason(
    sibling: _HostDaemonRecord, server_url: str | None
) -> str | None:
    """
    Explain why a same-workspace daemon can't serve this machine, if it can't.

    The requested URL is probed first because the sibling's own credentials
    may be what expired. A sibling that may still reconnect is not refused,
    since a competing daemon would take over its connection.

    :param sibling: Live daemon found by :func:`_same_workspace_daemon`.
    :param server_url: Requested server URL, e.g.
        ``"https://example.databricks.com/api/2.0/omnigent"``.
    :returns: ``None`` when the sibling's host is online, still starting, or
        its status is unknown, else a short reason, e.g.
        ``"its server rejected its sign-in (HTTP 401)"``.
    """
    if time.time() - sibling.started_at < _DAEMON_REUSE_MIN_AGE_S:
        return None
    probes = [sibling]
    if server_url:
        probes.insert(0, _record_probed_through(sibling, server_url))
    deadline = time.monotonic() + _DAEMON_RECONNECT_GRACE_S
    while True:
        results = [_daemon_host_status_probe(probe) for probe in probes]
        if any(_host_status_reports_online(result) for result in results):
            return None
        # Failed or unrecognized probes may just mean this command can't sign
        # in to either URL, so only the server's own answer counts.
        if not any(_host_status_reports_offline(result) for result in results):
            return None
        if time.monotonic() >= deadline:
            break
        time.sleep(0.5)
    own = results[-1]
    if own is not None and own.status_code in (401, 403):
        return f"its server rejected its sign-in (HTTP {own.status_code})"
    if own is not None and own.status_code == 0:
        return "it can't reach its server"
    return "its host is not connected to the server"


def _offline_same_workspace_daemon_error(
    sibling: _HostDaemonRecord, reason: str
) -> click.ClickException:
    """
    Build the refusal for a same-workspace daemon that isn't connected.

    :param sibling: Live daemon found by :func:`_same_workspace_daemon`.
    :param reason: Why it can't serve, from
        :func:`_same_workspace_daemon_offline_reason`.
    :returns: An exception naming the daemon and how to recover it.
    """
    # The recorded URL may carry userinfo credentials; never echo them.
    display = _registration_target_display(sibling)
    return click.ClickException(
        "A host daemon is already running for this workspace under another URL "
        f"({_describe_pid(sibling.pid)}, target={display}), but {reason}. "
        "A second one would take over its connection once it reconnects. If its "
        f"sign-in expired, run `{cli_invocation()} login {display}`; otherwise stop "
        f"it with `{_host_stop_command(display)}` and retry."
    )


def _local_daemon_serves_target(target: str, server_url: str | None) -> bool:
    """
    Check whether the local daemon already serves a requested URL target.

    :param target: Normalized daemon target, e.g.
        ``"http://127.0.0.1:8123"``.
    :param server_url: Requested server URL, or ``None`` for local mode.
    :returns: ``True`` if the live local daemon already serves *target*.
    """
    if not server_url:
        return False
    local_record = _find_daemon_record(_LOCAL_DAEMON_MARKER)
    if local_record is None or not _pid_alive(local_record.pid):
        return False
    local_url = local_server_url_if_healthy()
    return local_url is not None and local_url.rstrip("/") == target


def _spawn_host_daemon_process(
    *,
    args: list[str],
    env: dict[str, str],
) -> _SpawnedDaemonProcess | None:
    """
    Spawn the background host daemon and attach its log file.

    :param args: Process argv, e.g. ``["python", "-m", "..."]``.
    :param env: Allowlisted daemon environment.
    :returns: Spawned process metadata, or ``None`` if spawn fails.
    """
    from omnigent.process_logging import (
        PROCESS_LOG_FILE_ENV_VAR,
        child_logging_popen_kwargs,
        open_process_log_file,
    )

    log_path, log_fh = open_process_log_file("host")
    env = {**env, PROCESS_LOG_FILE_ENV_VAR: str(log_path)}
    try:
        with child_logging_popen_kwargs(env) as logging_kwargs:
            proc = subprocess.Popen(
                args,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=log_fh,
                stderr=log_fh,
                **_proc.spawn_kwargs(),
                **logging_kwargs,
            )
    except OSError:
        return None
    finally:
        log_fh.close()
    return _SpawnedDaemonProcess(pid=proc.pid, log_path=str(log_path), process=proc)


def _stop_spawned_host_daemon_process(
    spawned: _SpawnedDaemonProcess,
    *,
    grace_timeout: float = _HOST_DAEMON_STOP_GRACE_S,
) -> None:
    """Stop a daemon child started by this invocation."""
    proc = spawned.process
    if proc is not None:
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=grace_timeout)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait()
        return

    if not _pid_alive(spawned.pid):
        return
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(spawned.pid, signal.SIGTERM)
    deadline = time.monotonic() + grace_timeout
    while time.monotonic() < deadline:
        if not _pid_alive(spawned.pid):
            return
        time.sleep(0.05)
    with contextlib.suppress(ProcessLookupError, PermissionError):
        os.kill(spawned.pid, getattr(signal, "SIGKILL", signal.SIGTERM))


def _delete_spawned_daemon_record(target: str, spawned: _SpawnedDaemonProcess) -> None:
    """Delete *target*'s record only when the spawned child owns it."""
    record = _find_daemon_record(target)
    if record is not None and record.pid == spawned.pid:
        _delete_daemon_record(record)


_DAEMON_CLAIM_TIMEOUT_S = 10.0


def _wait_for_daemon_claim(
    target: str,
    spawned: _SpawnedDaemonProcess,
    *,
    timeout_s: float = _DAEMON_CLAIM_TIMEOUT_S,
    server_url: str | None = None,
) -> _HostDaemonRecord | None:
    """Wait for a spawned daemon (or its concurrent winner) to claim *target*.

    A daemon that found another one already serving its workspace exits
    without claiming; the record returned then is that daemon's, under
    another target.
    """
    from omnigent.host.daemon_lifecycle import (
        WORKSPACE_PROBE_TIMEOUT_S,
        probe_workspace_id,
        resolve_daemon_workspace_id,
    )

    deadline = time.monotonic() + timeout_s
    # Remember only successful answers. A failed probe is retried at most every
    # half second, and no probe runs past the claim deadline.
    answers: dict[tuple[str, str | None], str] = {}
    failed_at: dict[tuple[str, str | None], float] = {}

    def probe(url: str, *, org_id: str | None = None) -> str | None:
        key = (url, org_id)
        if key in answers:
            return answers[key]
        now = time.monotonic()
        remaining = deadline - now
        if remaining <= 0 or now - failed_at.get(key, -1.0) < 0.5:
            return None
        answer = probe_workspace_id(
            url, org_id=org_id, timeout_s=min(remaining, WORKSPACE_PROBE_TIMEOUT_S)
        )
        if answer is None:
            failed_at[key] = time.monotonic()
            return None
        answers[key] = answer
        return answer

    requested_workspace: str | None = None
    while True:
        record = _find_daemon_record(target)
        if record is not None and _daemon_owner_is_live(record):
            return record
        # A yielding daemon exits 0; a crash stays a failed start with its log hint.
        if server_url and spawned.process is not None and spawned.process.poll() == 0:
            if requested_workspace is None:
                requested_workspace = resolve_daemon_workspace_id(server_url, probe=probe)
            sibling = (
                _same_workspace_daemon(server_url, workspace_id=requested_workspace, probe=probe)
                if requested_workspace is not None
                else None
            )
            if sibling is not None:
                return sibling
        if time.monotonic() >= deadline:
            return None
        # A losing child exits promptly, but the winner's process may still be
        # importing and writing the shared record from a concurrent launcher.
        time.sleep(0.02 if _pid_alive(spawned.pid) else 0.05)


def _foreground_daemon_record(
    *,
    target: str,
    server_url: str,
    host_id: str | None,
) -> _HostDaemonRecord:
    """
    Build the registry record for the current foreground host process.

    :param target: Normalized daemon target, e.g.
        ``"https://example.databricksapps.com"`` or ``"local"``.
    :param server_url: Concrete Omnigent server URL being connected to, e.g.
        ``"http://127.0.0.1:8123"``.
    :param host_id: Local host id, e.g. ``"host_abc123"``.
    :returns: Daemon registry record for ``os.getpid()``.
    """
    mode = "local" if target == _LOCAL_DAEMON_MARKER else "server"
    return _HostDaemonRecord(
        pid=os.getpid(),
        target=target,
        mode=mode,
        server_url=None if mode == "local" else _daemon_target_server_url(target),
        log_path=None,
        started_at=int(time.time()),
        host_id=host_id,
        resolved_server_url=server_url.rstrip("/") if mode == "local" else None,
        config_sig=server_config_signature(include_features=mode == "local"),
        org_pin=_host_databricks_org_pin(server_url) if mode == "server" else None,
    )


def _describe_pid(pid: int) -> str:
    """Name what actually holds *pid* — user and command — for error copy.

    Best-effort: any psutil failure degrades to the bare pid.
    """
    try:
        proc = psutil.Process(pid)
        user = proc.username()
        name = proc.name()
        return f"pid={pid} ({name}, user {user})"
    except Exception:  # noqa: BLE001 — diagnostics must never raise
        return f"pid={pid}"


def _pid_is_foreign(pid: int) -> bool:
    """Whether *pid* is owned by another user, so this account cannot signal it.

    ``os.kill(pid, 0)`` delivers no signal but runs the same permission check
    a real signal would: ``PermissionError`` (EPERM) means the process belongs
    to another user. Any other outcome (delivered, or the pid is gone) is not
    treated as foreign.
    """
    try:
        os.kill(pid, 0)
    except PermissionError:
        return True
    except OSError:
        return False
    return False


def _pid_is_recorded_daemon(record: _HostDaemonRecord) -> bool:
    """Whether *record*'s pid still names the recorded daemon, not a recycled pid.

    See :func:`omnigent.host.daemon_lifecycle.pid_is_recorded_daemon`.
    """
    from omnigent.host.daemon_lifecycle import pid_is_recorded_daemon

    return pid_is_recorded_daemon(record, pid_alive=_pid_alive)


def _live_daemon_conflict(record: _HostDaemonRecord) -> _HostDaemonRecord | None:
    """
    Find a live daemon that already serves a foreground record target.

    Liveness uses the record flock, falling back to a PID check (see
    :func:`_daemon_owner_is_live`).

    :param record: Foreground daemon record this process wants to claim.
    :returns: Conflicting live record, or ``None``.
    """
    existing = _find_daemon_record(record.target)
    if existing is not None and existing.pid != record.pid:
        if _daemon_owner_is_live(existing):
            return existing
        # Dead, or alive but not our daemon (pid recycled after a reboot):
        # the record is stale, not a conflict — prune it and start normally.
        if _pid_alive(existing.pid):
            click.echo(
                f"Removing stale daemon record for {_host_display_url(existing.target)!r}: "
                f"{_describe_pid(existing.pid)} is not this daemon (pid recycled).",
                err=True,
            )
        _delete_daemon_record(existing)
    if record.mode == "server" and record.server_url is not None:
        local_record = _find_daemon_record(_LOCAL_DAEMON_MARKER)
        if (
            local_record is not None
            and local_record.pid != record.pid
            and _daemon_owner_is_live(local_record)
            and local_record.resolved_server_url == record.server_url.rstrip("/")
        ):
            return local_record
        if (
            local_record is not None
            and local_record.pid != record.pid
            and not _daemon_owner_is_live(local_record)
        ):
            _delete_daemon_record(local_record)
        sibling = _same_workspace_daemon(record.server_url, host_id=record.host_id)
        if sibling is not None and sibling.pid != record.pid:
            return sibling
    return None


def _claim_foreground_daemon_record(
    record: _HostDaemonRecord,
) -> _HostDaemonRecord | None:
    """
    Persist a foreground daemon record unless a live duplicate exists.

    :param record: Foreground process record, e.g. one with
        ``pid == os.getpid()``.
    :returns: Previous record for the same target, or ``None``.
    :raises click.ClickException: If a live daemon already serves the
        same target.
    """
    conflict = _live_daemon_conflict(record)
    if conflict is not None:
        _raise_live_daemon_conflict(record, conflict)
    previous = _find_daemon_record(record.target)
    if (
        previous is not None
        and previous.pid != record.pid
        and not _pid_is_recorded_daemon(previous)
    ):
        # Stale for the same recycled-pid reason as the conflict path: the
        # recorded pid exists but is not our daemon.
        _delete_daemon_record(previous)
        previous = None
    elif previous is not None and not _pid_alive(previous.pid):
        _delete_daemon_record(previous)
        previous = None
    _write_daemon_record(record)
    return previous


def _raise_live_daemon_conflict(
    record: _HostDaemonRecord, conflict: _HostDaemonRecord
) -> NoReturn:
    """
    Refuse to start a foreground host next to a live daemon for the same server.

    :param record: Foreground daemon record this process wanted to claim.
    :param conflict: Live daemon record found by :func:`_live_daemon_conflict`
        or :func:`_same_workspace_daemon`.
    :raises click.ClickException: Always.
    """
    from omnigent.cli_diagnostics import SUPPRESS_RECOVERY_HINT_ATTR

    # server_url is None in local mode; "" makes the hint say --server "".
    stop_command = _host_stop_command(conflict.target if conflict.server_url else "")
    same_workspace = (
        conflict.mode == "server"
        and record.mode == "server"
        and _normalize_daemon_target(conflict.target) != record.target
    )
    if same_workspace:
        detail = (
            "A host daemon is already running for this workspace under another URL "
            f"({_describe_pid(conflict.pid)}, target={conflict.target}). A second one "
            "would take over its connection and back again. "
        )
    else:
        detail = (
            "A host daemon is already running for this server "
            f"({_describe_pid(conflict.pid)}, target={conflict.target}). "
        )
    if same_workspace and not _pid_is_foreign(conflict.pid):
        reason = _same_workspace_daemon_offline_reason(conflict, record.server_url)
        if reason is not None:
            # Don't suppress the recovery hint; the running daemon needs fixing.
            raise _offline_same_workspace_daemon_error(conflict, reason)
        exc = click.ClickException(
            detail + "It already connects this machine to the workspace, so there is "
            f"nothing more to do. Run `{cli_invocation()} host status` to see it."
        )
        # Nothing is wrong with the running daemon, so the stale-host
        # `stop` hint would point at the wrong fix.
        setattr(exc, SUPPRESS_RECOVERY_HINT_ATTR, True)
        raise exc
    if _pid_is_foreign(conflict.pid):
        # Another user owns the daemon: `host stop` on this account can only
        # clear the shared registry record, not signal the process — and a
        # service-managed daemon respawns. Point at remedies that work
        # instead of a stop that cannot.
        raise click.ClickException(
            detail + "It is owned by another user, so it cannot be stopped from this "
            f"account: `{stop_command}` only clears the shared registry record "
            "(and a service-managed daemon respawns). Ask that user to stop it, "
            "or set OMNIGENT_DATA_DIR to a directory only you use to run your "
            "own host."
        )
    raise click.ClickException(
        detail + f"Run `{cli_invocation()} host status` to inspect it or `{stop_command}` "
        "to stop it first."
    )


# How long a foreground host retries the workspace lock: a starting daemon
# holds it for at most its workspace discovery budget, then claims or yields.
_FOREGROUND_WORKSPACE_LOCK_WAIT_S = WORKSPACE_DISCOVERY_BUDGET_S + 1.0


def _claim_foreground_workspace(
    record: _HostDaemonRecord, server_url: str, *, workspace_id: str | None
) -> DaemonLifecycleLock | None:
    """
    Hold the one-daemon-per-workspace lock for a foreground host.

    :param record: Foreground record this process claimed.
    :param server_url: Server URL the host connects to.
    :param workspace_id: Workspace *server_url* reaches, e.g. ``"123"``, or
        ``None`` when unknown.
    :returns: The held lock, or ``None`` when the workspace is unknown.
    :raises click.ClickException: If another daemon holds the workspace.
    """
    from omnigent.host.daemon_lifecycle import DaemonLifecycleLock, find_same_workspace_daemon

    if record.host_id is None or workspace_id is None:
        return None
    lock = DaemonLifecycleLock.for_workspace(
        record.host_id, workspace_id, base_dir=_HOST_PID_PATH.parent
    )
    deadline = time.monotonic() + _FOREGROUND_WORKSPACE_LOCK_WAIT_S
    while lock.try_acquire() is False:
        holder = find_same_workspace_daemon(
            _list_daemon_records(),
            server_url=server_url,
            host_id=record.host_id,
            is_live=_daemon_owner_is_live,
            workspace_id=workspace_id,
        )
        if holder is not None:
            _raise_live_daemon_conflict(record, holder)
        if time.monotonic() >= deadline:
            raise click.ClickException(
                f"Another host daemon on this machine already serves workspace {workspace_id}. "
                f"Run `{cli_invocation()} host status --all` to see it."
            )
        # A daemon starting on another URL may yield to this host's record.
        time.sleep(0.2)
    try:
        _write_daemon_record(_HostDaemonRecord(**{**asdict(record), "workspace_id": workspace_id}))
    except BaseException:
        lock.release()
        raise
    return lock


def _restore_replaced_daemon_record(
    record: _HostDaemonRecord,
    previous: _HostDaemonRecord | None,
) -> None:
    """
    Restore the record replaced by a foreground host process.

    If another process has already written a newer record for the same
    target, this function leaves it untouched.

    :param record: Foreground daemon record written by this process.
    :param previous: Previous record returned by
        :func:`_claim_foreground_daemon_record`, or ``None``.
    """
    current = _read_daemon_record(_daemon_record_path(record.target))
    if current is None:
        return
    if current.pid != record.pid or current.started_at != record.started_at:
        return
    if previous is None:
        _delete_daemon_record(record)
        return
    _write_daemon_record(previous)


def _load_or_create_host_id() -> str | None:
    """
    Load or create the host id used by a foreground host process.

    :returns: Host id from local config, e.g. ``"host_abc123"``, or
        ``None`` if the identity file cannot be created.
    """
    host_id = _load_existing_host_id()
    if host_id is not None:
        return host_id
    from omnigent.host.identity import load_or_create_host_identity

    try:
        return load_or_create_host_identity().host_id
    except (OSError, ValueError):
        # OSError: identity file unwritable. ValueError: a malformed persisted /
        # env host_id — a foreground host has nothing to key on, so degrade to
        # None; the loud fail-fast is on the `omnigent host` connect path.
        return None


def _ensure_host_daemon(server_url: str | None) -> bool:
    """Start or reuse a host daemon for one target.

    :param server_url: Omnigent server URL the daemon connects to, or ``None``
        for local mode — the daemon starts (or reuses) a persistent local
        Omnigent server and connects to that.
    :returns: ``True`` when a config (auth source) change tore down this
        target's daemon, whether it was respawned or another URL's daemon now
        serves the workspace — the caller should ask the user to re-run
        rather than continue this command mid-restart. ``False`` for a plain
        reuse, a transparent tunnel-health heal, or a first spawn.
    """
    ensure_started_at = time.monotonic()
    target = _normalize_daemon_target(server_url)
    existing_before = _find_daemon_record(target)
    process_was_running = existing_before is not None and _daemon_owner_is_live(existing_before)

    def _record_host_state(action: str, *, running_before: bool = process_was_running) -> None:
        record_startup_event(
            "host_state_observed",
            details={
                "host_mode": "remote" if server_url else "local",
                "host_process_state_at_launch": "running" if running_before else "not_running",
                "host_process_action": action,
                "host_ensure_elapsed_ms": round((time.monotonic() - ensure_started_at) * 1000, 3),
            },
        )

    decision = _reuse_existing_daemon_record(target)
    if decision.reuse:
        _record_host_state("reused")
        return False
    if not decision.config_changed and _local_daemon_serves_target(target, server_url):
        _record_host_state("reused_local_daemon", running_before=True)
        return False
    sibling = _same_workspace_daemon(server_url)
    if sibling is not None and server_url:
        _require_compatible_daemon(sibling, server_url)
    if sibling is not None:
        reason = _same_workspace_daemon_offline_reason(sibling, server_url)
        if reason is not None:
            _record_host_state("same_workspace_daemon_offline", running_before=True)
            raise _offline_same_workspace_daemon_error(sibling, reason)
        _record_host_state("reused_same_workspace_daemon", running_before=True)
        # Report the config change even when an existing workspace daemon is reused.
        return decision.config_changed

    _HOST_PID_PATH.parent.mkdir(parents=True, exist_ok=True)
    mode_args = ["--local"] if not server_url else ["--server", server_url]
    # Match runner/zygote startup: keep workspace code out of runtime imports
    # without changing the caller's working directory or agent workspace.
    args = [sys.executable, "-P", "-m", "omnigent.host._daemon_entry", *mode_args]
    config_sig = server_config_signature(include_features=not server_url)
    daemon_env = _build_host_daemon_env(server_url=server_url)
    daemon_env[DAEMON_CONFIG_SIG_ENV_VAR] = config_sig
    expected_host_id = _load_existing_host_id()
    spawned = _spawn_host_daemon_process(args=args, env=daemon_env)
    if spawned is None:
        _record_host_state("start_failed")
        return False
    claimed = _wait_for_daemon_claim(target, spawned, server_url=server_url)
    if claimed is not None and _normalize_daemon_target(claimed.target) != target:
        # The spawned daemon yielded to this one; it may still be offline.
        reason = _same_workspace_daemon_offline_reason(claimed, server_url)
        if reason is not None:
            _record_host_state("same_workspace_daemon_offline", running_before=True)
            raise _offline_same_workspace_daemon_error(claimed, reason)
        _record_host_state("reused_same_workspace_daemon", running_before=True)
        return decision.config_changed
    if claimed is None:
        _record_host_state("start_timeout")
        _stop_spawned_host_daemon_process(spawned)
        _delete_spawned_daemon_record(target, spawned)
        # The spawned daemon (or a concurrent winner) never wrote its record:
        # it likely crashed during startup. Point at its log so the failure is
        # diagnosable instead of silently absent from `host status`.
        raise click.ClickException(
            f"Host daemon for {target!r} did not claim its registry record within "
            f"{_DAEMON_CLAIM_TIMEOUT_S:.0f}s and was stopped. See {spawned.log_path}."
        )
    expected_host_id = expected_host_id or _load_existing_host_id()
    if expected_host_id is not None and normalize_uuid(claimed.host_id) != normalize_uuid(
        expected_host_id
    ):
        _record_host_state("start_identity_mismatch")
        _stop_spawned_host_daemon_process(spawned)
        _delete_spawned_daemon_record(target, spawned)
        actual_host_id = claimed.host_id or "<missing>"
        raise click.ClickException(
            f"Host daemon for {target!r} registered as {actual_host_id!r}, but this "
            f"invocation requested {expected_host_id!r}. The spawned daemon was stopped. "
            "Check OMNIGENT_HOST_ID, OMNIGENT_HOST_NAME, and OMNIGENT_CONFIG_HOME. "
            f"See {spawned.log_path}."
        )
    if claimed.pid != spawned.pid:
        action = "started_concurrently_during_launch"
    elif process_was_running:
        action = "restarted_during_launch"
    else:
        action = "started_during_launch"
    _record_host_state(action)
    return decision.config_changed


def _reuse_host_daemon_if_compatible(server_url: str) -> bool:
    """Check for a compatible warm host without spawning or stopping a process."""
    from omnigent.util.server_url import is_workspace_hosted_url

    if is_workspace_hosted_url(server_url) and _selected_org_id(server_url) is None:
        return False
    existing = _find_daemon_record(_normalize_daemon_target(server_url))
    if existing is not None and _daemon_owner_is_live(existing):
        return not (
            existing.log_path is not None and _daemon_host_identity_changed(existing)
        ) and _daemon_binding_matches(existing, server_url)
    sibling = _same_workspace_daemon(server_url)
    return (
        sibling is not None
        and _daemon_binding_matches(sibling, server_url)
        and _same_workspace_daemon_offline_reason(sibling, server_url) is None
    )


def _build_host_daemon_env(
    *,
    server_url: str | None,
) -> dict[str, str]:
    """
    Build the environment for the background host daemon.

    Remote daemons connect to an already-running Omnigent server, so they only
    need process essentials, TLS trust, Databricks auth, and explicitly
    configured harness credentials. Local daemons also start the local Omnigent
    server, which must inherit Omnigent config plus provider credentials such as
    ``OPENAI_API_KEY`` and ``OPENAI_BASE_URL``. Both modes are allowlisted:
    local mode carries the runtime/provider vars needed by the local server,
    but unrelated shell secrets are not inherited merely because the daemon
    runs on the user's machine. Runners launched by the daemon apply
    :func:`omnigent.host.connect._build_runner_env` separately.
    Passthrough names and saved provider references are trusted host-owner inputs.

    :param server_url: Omnigent server URL for remote mode, e.g.
        ``"https://example.databricksapps.com"``, or a falsey value
        such as ``None`` / ``""`` for local daemon mode.
    :returns: Environment dict for ``subprocess.Popen``.
    """
    from omnigent.errors import OmnigentError
    from omnigent.host.connect import (
        _RUNNER_ENV_ALLOWLIST,
        _RUNNER_ENV_ALLOWLIST_PREFIXES,
        RUNNER_ENV_PASSTHROUGH_ENV_VAR,
    )
    from omnigent.host.extension import HOST_EXTENSION_ENV_VAR
    from omnigent.host.identity import (
        HOST_ID_ENV_VAR,
        HOST_NAME_ENV_VAR,
        HOST_TOKEN_ENV_VAR,
    )
    from omnigent.onboarding.provider_config import _load_config, provider_credential_env_vars

    forwarded_names = {
        name.strip()
        for name in os.environ.get(RUNNER_ENV_PASSTHROUGH_ENV_VAR, "").split(",")
        if name.strip()
    }
    with contextlib.suppress(OSError, OmnigentError):
        # A reusable daemon must use host config, independent of session overlays.
        forwarded_names.update(provider_credential_env_vars(_load_config()))

    identity_env_vars = frozenset(
        {
            HOST_ID_ENV_VAR,
            HOST_NAME_ENV_VAR,
            HOST_TOKEN_ENV_VAR,
        }
    )

    if not server_url:
        from omnigent.telemetry.environment import CI_ENV_VARS

        # The local server detects CI and usage opt-outs in its own environment.
        local_server_env_vars = (
            _LOCAL_DAEMON_ENV_ALLOWLIST
            | CI_ENV_VARS
            | {
                "DISABLE_TELEMETRY",
                "DO_NOT_TRACK",
            }
        )
        daemon_env_prefixes = (*_RUNNER_ENV_ALLOWLIST_PREFIXES, *_LOCAL_DAEMON_ENV_PREFIXES)
        env = {
            key: value
            for key, value in os.environ.items()
            if key in _RUNNER_ENV_ALLOWLIST
            or key in local_server_env_vars
            or key.lower() in _HOST_DAEMON_PROXY_ENV_ALLOWLIST
            or key in identity_env_vars
            or key == HOST_EXTENSION_ENV_VAR
            or key in forwarded_names
            or key.startswith(daemon_env_prefixes)
        }
    else:
        # Allowlist the remote daemon's environment (W8): pass process
        # essentials + TLS trust + standard proxy selectors + the user's
        # Databricks auth (the daemon authenticates to the server with it), but
        # only explicitly configured provider credentials, not ambient secrets.
        daemon_env_prefixes = (*_RUNNER_ENV_ALLOWLIST_PREFIXES, "DATABRICKS_")
        env = {
            key: value
            for key, value in os.environ.items()
            if key in _RUNNER_ENV_ALLOWLIST
            or key.lower() in _HOST_DAEMON_PROXY_ENV_ALLOWLIST
            or key in identity_env_vars
            or key == HOST_EXTENSION_ENV_VAR
            or key in forwarded_names
            or key.startswith(daemon_env_prefixes)
        }
    # The daemon outlives the dispatch that spawned it and is reused by later
    # invocations, so a dispatch-scoped caller trace context must not stick to
    # it — a reused daemon would funnel every later run into the first
    # caller's (long-dead) trace.
    from omnigent.runtime.telemetry import (
        DISPATCH_TRACEPARENT_ENV_VAR,
        DISPATCH_TRACESTATE_ENV_VAR,
    )

    env.pop(DISPATCH_TRACEPARENT_ENV_VAR, None)
    env.pop(DISPATCH_TRACESTATE_ENV_VAR, None)
    from omnigent.cli_auth import PINNED_DATABRICKS_ORG_ENV_VAR

    env.pop(PINNED_DATABRICKS_ORG_ENV_VAR, None)
    pin = _host_databricks_org_pin(server_url)
    if pin is not None:
        env[PINNED_DATABRICKS_ORG_ENV_VAR] = pin
    return env


def _read_host_pid_file() -> tuple[int, str] | None:
    """Read the host daemon PID file (two lines: PID and server URL).

    :returns: ``(pid, server_url)`` if well-formed, ``None`` otherwise.
    """
    if not _HOST_PID_PATH.exists():
        return None
    try:
        lines = _HOST_PID_PATH.read_text(encoding="utf-8").strip().splitlines()
        if len(lines) < 2:
            return None
        return int(lines[0]), lines[1]
    except (ValueError, OSError):
        return None


def _host_daemon_alive() -> bool:
    """Check whether the local-mode host daemon is still alive.

    :returns: ``True`` if a local daemon record exists and its process
        is running.
    """
    existing = _find_daemon_record(_LOCAL_DAEMON_MARKER)
    if existing is None:
        return False
    return _pid_alive(existing.pid)


# Generous because a port-contended spawn boots TWICE: the bind-race loser
# runs to its natural EADDRINUSE exit (completing DB migrations) before the
# free-port respawn cold-boots — see ensure_local_omnigent_server.
_LOCAL_SERVER_DISCOVER_TIMEOUT_S = 120.0


def _verified_databricks_org_id(
    response: httpx.Response, requested_org_id: str | None
) -> str | None:
    """Check a successful auth probe's workspace before saving login details.

    Older deployments omit the identity header; retain their successfully
    authenticated selector. A reported identity must agree with the request.
    """
    reported_org_id = response.headers.get("x-databricks-org-id", "").strip() or None
    if requested_org_id and reported_org_id and requested_org_id != reported_org_id:
        from omnigent.cli_diagnostics import SUPPRESS_RECOVERY_HINT_ATTR

        exc = click.ClickException(
            f"Requested workspace {requested_org_id}, but the server reports "
            f"workspace {reported_org_id}. The server URL may be truncated or "
            "point to a different workspace. Copy the full Omnigent URL from "
            "the intended workspace and retry. Saved Omnigent login details were not changed."
        )
        setattr(exc, SUPPRESS_RECOVERY_HINT_ATTR, True)
        raise exc
    return reported_org_id or requested_org_id


def _persist_databricks_org_id(server: str, org_id: str) -> None:
    """Save a verified selector with an actionable error on write failure."""
    from omnigent.cli_auth import store_databricks_org_id
    from omnigent.cli_diagnostics import SUPPRESS_RECOVERY_HINT_ATTR

    try:
        store_databricks_org_id(server, org_id)
    except OSError as error:
        exc = click.ClickException(
            "Could not persist the workspace routing selector. "
            "Check that the Omnigent data directory is writable, then retry."
        )
        setattr(exc, SUPPRESS_RECOVERY_HINT_ATTR, True)
        raise exc from error


def _ensure_databricks_server_auth(server: str, *, non_interactive: bool = False) -> None:
    """Sign in (or fail with the login hint) for Databricks-fronted servers.

    Probes ``/v1/me`` with whatever credentials the auth chain can mint
    today. A non-200 answer that carries the Databricks edge signature
    (302 to the workspace OAuth page, or a DatabricksRealm 401) means
    the run would otherwise die much later with an opaque "non-JSON
    response (status=302)" traceback from the session-create call. A
    rejected bearer can hide that signature behind a bare 401/403, so the
    probe falls back to the saved workspace or an unauthenticated retry.
    It then asks the SDK for a fresh workspace token before prompting a
    TTY or giving headless invocations the exact login command.

    Non-Databricks postures are deliberately left alone: local accounts
    servers auto-authenticate downstream (magic-link redeem), and
    header-mode servers answer 200 outright.

    :param server: Remote server base URL without a trailing slash,
        e.g. ``"https://myapp-123.aws.databricksapps.com"``.
    :param non_interactive: When ``True``, never run the browser login —
        emit the same fail-loud hint a headless invocation gets, even on a
        TTY. Lets callers (e.g. ``omnigent host --non-interactive``) keep
        their scripted, no-prompt behavior.
    :raises click.ClickException: When the server is Databricks-fronted,
        no credentials resolve, and the login flow is suppressed (stdin is
        not a TTY or ``non_interactive`` is set) — or the login flow itself
        fails.
    """
    import httpx as _httpx

    from omnigent.chat import (
        _forget_refused_credential,
        _remember_accepted_credential,
        _remote_headers,
    )
    from omnigent.cli_auth import (
        is_workspace_hosted_url,
        load_databricks_org_id,
        load_databricks_workspace_host,
        pin_databricks_org_id,
        pinned_databricks_org_id,
        store_databricks_auth,
    )
    from omnigent.inner.databricks_executor import _forget_remembered_profile

    org_id = load_databricks_org_id(server)
    headers = _remote_headers(server_url=server, host_id=None)
    try:
        probe = _httpx.get(f"{server}/v1/me", headers=headers, timeout=10.0)
    except _httpx.HTTPError as error:
        if is_workspace_hosted_url(server) and org_id is None:
            raise click.ClickException(
                "Could not verify the workspace before starting its host. "
                "Check your connection and retry, or select the workspace with ?o=<org-id>."
            ) from error
        # Unreachable / transient: let the connect path raise its own,
        # already-actionable error rather than failing the pre-flight.
        return
    if probe.status_code == 200:
        org_id = _verified_databricks_org_id(probe, org_id)
        if is_workspace_hosted_url(server):
            if org_id:
                _persist_databricks_org_id(server, org_id)
            # Bind the verified response, not a later read of the shared login file.
            pin_databricks_org_id(server, org_id)
        _remember_accepted_credential(server, headers.get("Authorization"))
        return
    # Neither later clients nor the recovery below may reuse what was refused.
    _forget_refused_credential(server)
    workspace_host = _databricks_workspace_login_target(server, probe)
    credential_rejected = False
    if workspace_host is None and probe.status_code in (401, 403):
        # A rejected bearer can hide the edge signature. Prefer the saved
        # workspace; otherwise re-probe without credentials.
        workspace_host = load_databricks_workspace_host(server)
        if workspace_host is None and "Authorization" in headers:
            try:
                unauthed_probe = _httpx.get(
                    f"{server}/v1/me", headers=_client_identity_headers(), timeout=10.0
                )
            except _httpx.HTTPError as error:
                if is_workspace_hosted_url(server) and org_id is None:
                    raise click.ClickException(
                        "Could not verify the workspace before starting its host. "
                        "Check your connection and retry."
                    ) from error
                return
            workspace_host = _databricks_workspace_login_target(server, unauthed_probe)
        credential_rejected = workspace_host is not None and "Authorization" in headers
    if workspace_host is None:
        return
    _forget_remembered_profile(workspace_host)
    auth_info = _databricks_workspace_auth_info(workspace_host, org_id)
    if auth_info is not None:
        if org_id is None:
            org_id = _workspace_hosted_profile_org_id(
                server, workspace_host, auth_info.profile_name
            )
        refreshed_probe = _verify_databricks_server_token(server, auth_info.token, org_id)
        if refreshed_probe.status_code == 200:
            org_id = _verified_databricks_org_id(refreshed_probe, org_id)
            store_databricks_auth(server, workspace_host, org_id=org_id)
            if is_workspace_hosted_url(server):
                pin_databricks_org_id(server, org_id)
            _keep_verified_workspace_auth(server, workspace_host, auth_info)
            return
    # User-facing: show the display form (the workspace /omnigent URL, with
    # ?o= when known), not the internal API mount; it round-trips through
    # `omnigent login` back to the same API base.
    display = ServerUrl(api_base=server, org_id=org_id).display
    login_cmd = f"omnigent login {display}"
    state = (
        f"Your Databricks credential for {display} has expired or was revoked"
        if credential_rejected
        else f"Not signed in to {display}"
    )
    if non_interactive or not sys.stdin.isatty():
        raise click.ClickException(
            f"{state} (Databricks-fronted; /v1/me answered "
            f"HTTP {probe.status_code}). Run `{login_cmd}` and retry."
        )
    click.echo(f"{state} — running `{login_cmd}` first.")
    # Preserve an explicit selector after normalization stripped the query.
    # Without one, let the browser login resolve and bind its own workspace.
    _databricks_login(
        server,
        workspace_host,
        org_id=pinned_databricks_org_id(server) or _org_id_from_url(server),
    )


def _ensure_backend(server: str | None) -> str:
    """Ensure the host daemon is running and return the Omnigent server URL.

    The daemon is the single backend for ``attach`` / ``run`` / ``claude`` /
    ``codex``: it spawns the runner and, in local mode, the Omnigent server too.
    The CLI is a pure client of the returned URL.

    :param server: ``--server`` value after config fallback. A non-empty
        value targets that (remote or explicit-local) server. ``None`` or
        ``""`` selects local mode: the daemon starts (or reuses) a
        persistent local Omnigent server and this returns its discovered loopback
        URL.
    :returns: A concrete base URL, e.g. ``"http://127.0.0.1:8123"`` or the
        remote URL passed in.
    :raises click.ClickException: If local mode's server never becomes
        reachable.
    """
    from omnigent._runner_startup import (
        STARTUP_PHASE_CONNECTING_REMOTE,
        STARTUP_PHASE_LOCAL_SERVER,
        STARTUP_PHASE_STARTING,
        runner_startup_progress,
    )

    if server:
        # Remote / explicit-server mode: the server isn't ours to restart, so
        # there's no auth-mode-flip "re-run" to surface (config_changed is
        # always False for a non-local target). Expand a bare workspace URL
        # to its /api/2.0/omnigent mount, then sign in first when the
        # server is Databricks-fronted and we hold no usable credentials —
        # otherwise the session-create call deep in the REPL bring-up
        # surfaces the edge redirect as an opaque non-JSON-response
        # traceback.
        server = _resolve_server_url(server).api_base
        from omnigent.util.server_url import is_workspace_hosted_url

        with runner_startup_progress(initial_message=STARTUP_PHASE_CONNECTING_REMOTE):
            if is_workspace_hosted_url(server) and _selected_org_id(server) is None:
                # Discover routing before the host snapshots its binding.
                _ensure_databricks_server_auth(server)
                _ensure_host_daemon(server)
            else:
                # A known selector is already pinned by URL resolution. Keep
                # token minting and the auth probe hidden under daemon startup.
                with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
                    auth_context = contextvars.copy_context()
                    daemon_context = contextvars.copy_context()
                    auth_future = pool.submit(
                        auth_context.run, _ensure_databricks_server_auth, server
                    )
                    daemon_future = pool.submit(daemon_context.run, _ensure_host_daemon, server)
                    auth_future.result()
                    daemon_future.result()
        return server
    # Local mode: the daemon spawns (or reuses) a persistent local Omnigent server.
    # On a cold start this is the longest silent gap between the user pressing
    # Enter and any output, so render a spinner whose label tracks the step.
    # It clears on context exit — before any auth-mode-change echo below and
    # before the REPL/terminal the caller brings up — and falls back to plain
    # stderr lines off a TTY (CI, daemon logfiles).
    with runner_startup_progress(initial_message=STARTUP_PHASE_STARTING) as progress:
        config_changed = _ensure_host_daemon(None)
        progress.update(STARTUP_PHASE_LOCAL_SERVER)
        local_url = _discover_local_server_url()
    _update_daemon_resolved_server_url(_LOCAL_DAEMON_MARKER, local_url)
    if config_changed:
        _exit_for_auth_mode_change(local_url)
    return local_url


def _exit_for_auth_mode_change(base_url: str) -> None:
    """Tell the user the server was restarted in a new mode, then exit clean.

    The local Omnigent server bakes its auth posture (header vs accounts, cookie
    secret) at boot, so an ``OMNIGENT_AUTH_ENABLED`` flip restarts it
    via :func:`_ensure_host_daemon`. Continuing the *same* command across
    that restart is brittle — the in-flight session/credential/terminal
    bring-up straddles two server identities. Instead we stop here with a
    clear, actionable message and exit 0, so the next ``omnigent run`` is
    a clean single-mode start. When the new mode is accounts and no admin
    exists yet, point the user at the one-time setup URL.

    :param base_url: The freshly-restarted Omnigent server URL, e.g.
        ``"http://127.0.0.1:6767"``.
    :returns: Never returns — raises ``SystemExit(0)``.
    :raises SystemExit: Always, with code 0 (a clean, expected stop).
    """
    needs_admin_setup = False
    result = _host_http_json(base_url=base_url, method="GET", path="/v1/info")
    if result.status_code == 200 and isinstance(result.body, dict):
        needs_admin_setup = bool(
            result.body.get("accounts_enabled") and result.body.get("needs_setup")
        )

    click.echo("", err=True)
    click.echo("  ✓ Auth mode changed — the local server was restarted to match.", err=True)
    if needs_admin_setup:
        click.echo(
            f"  Create your one-time admin account at  {base_url.rstrip('/')}  "
            "(it may have opened automatically),",
            err=True,
        )
        click.echo(f"  then re-run `{cli_invocation()} run` to start.", err=True)
    else:
        click.echo(f"  Re-run `{cli_invocation()} run` to start.", err=True)
    click.echo("", err=True)
    raise SystemExit(0)


def _discover_local_server_url(
    timeout: float = _LOCAL_SERVER_DISCOVER_TIMEOUT_S,
) -> str:
    """Poll until the daemon-started local Omnigent server is reachable.

    In local mode the daemon owns the Omnigent server; the CLI discovers its URL
    via the local-server pidfile + ``/health`` rather than starting it
    itself.

    :param timeout: Max seconds to wait, e.g. ``60.0``.
    :returns: The loopback server URL, e.g. ``"http://127.0.0.1:8123"``.
    :raises LocalServerStartupError: If the daemon exits first, or the server
        does not come up within the timeout.
    """
    import time

    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        url = local_server_url_if_healthy()
        if url is not None:
            return url
        if not _host_daemon_alive():
            # The server crashed in the daemon's subprocess; surface its
            # sanitized log tail here (attributed by daemon PID) — terminal
            # stderr is the only place the user actually looks.
            record = _find_daemon_record(_LOCAL_DAEMON_MARKER)
            daemon_pid = record.pid if record is not None else None
            detail = ""
            tail_info = consume_failed_server_log_tail(daemon_pid)
            if tail_info is not None:
                tail_path, tail = tail_info
                detail = f"\n  Server log: {tail_path}\n\n  Last 50 lines:\n{tail}"
            raise LocalServerStartupError(
                "The local daemon exited before its Omnigent server became ready. "
                f"See logs under {process_log_dir_reference('host')} and "
                f"{process_log_dir_reference('server')}." + detail
            )
        time.sleep(0.2)
    raise LocalServerStartupError(
        f"Timed out after {timeout:.0f}s waiting for the local Omnigent server to "
        f"start. See {process_log_dir_reference('server')} for details."
    )


@dataclass
class _CliRunnerProcess:
    """Runner subprocess metadata for the ``omnigent server`` command.

    :param proc: Runner subprocess handle.
    :param runner_id: Runner id used for the WS tunnel, e.g.
        ``"runner_0123456789abcdef"``.
    :param tunnel_token: Secret token that binds the tunnel to
        ``runner_id``, e.g. ``"uA6Zz..."``.
    """

    proc: subprocess.Popen[bytes]
    runner_id: str
    tunnel_token: str
    log_path: Path | None = None


def _start_cli_runner_process(
    *,
    server_url: str,
    tunnel_token: str | None = None,
    runner_id: str | None = None,
    workspace_cwd: str | Path | None = None,
    capture_logs: bool = False,
    log_dir: str | Path | None = None,
    prewarm_spec_path: str | Path | None = None,
    isolate_session: bool = False,
    extra_env: dict[str, str] | None = None,
) -> _CliRunnerProcess:
    """Start the out-of-process runner used by CLI server flows.

    The runner always connects back over the WebSocket tunnel. Local
    ``omnigent server`` passes its loopback URL; ``run --server``
    passes the remote Omnigent server URL.

    For remote Databricks-fronted servers, the runner subprocess
    authenticates via the stored ``omnigent login`` record (or
    ambient Databricks SDK credentials). Tokens are refreshed
    transparently on each WebSocket reconnect and HTTP callback —
    no static token is passed via environment variable.

    :param server_url: Server base URL, e.g.
        ``"http://127.0.0.1:6767"``.
    :param tunnel_token: Optional binding token for the runner id,
        e.g. ``"uA6Zz..."``. ``None`` generates a fresh token.
    :param runner_id: Optional runner id to advertise. ``None``
        uses a per-run token-bound id for authenticated remote
        servers, or the stable runner id from
        :func:`omnigent.runner.identity.get_stable_runner_id`
        for unauthenticated local servers.
    :param workspace_cwd: Optional local workspace root to expose
        to runner-local filesystem tools when a spec uses the
        placeholder cwd ``"."``. Remote ``run/attach --server``
        passes the CLI launch cwd so local runner tools operate
        in the user's project checkout.
    :param capture_logs: When True, redirect the runner
        subprocess's stdout/stderr to a per-run temp log file
        instead of inheriting the parent's stdio. The attach-remote
        flow sets this so runner WARNINGs (e.g. expected
        tunnel-dispatch failures like sandbox-unsupported)
        don't paint onto the REPL terminal.
    :param log_dir: Optional base log directory to use when
        ``capture_logs`` is true. Defaults to the shared
        ``~/.omnigent/logs`` location; tests should pass a
        temporary directory to avoid writing to the developer's
        real home.
    :param prewarm_spec_path: Optional YAML path; the runner registers
        its MCP routing metadata during startup without opening transports.
    :param isolate_session: ``True`` for shared-host runners;
        enables per-session workspace isolation so each
        session gets its own subdirectory. ``False`` (default)
        lets the agent see the project root directly.
    :param extra_env: Optional mapping of additional environment
        variables overlaid on top of ``os.environ`` for the runner
        subprocess. Used by tests to route the runner at a mock LLM
        server instead of the ambient API endpoint.
    :returns: The spawned runner process metadata.
    :raises click.ClickException: If the runner exits immediately.
    """
    from omnigent.process_logging import (
        PROCESS_LOG_FILE_ENV_VAR,
        child_logging_popen_kwargs,
        open_process_log_file,
    )
    from omnigent.runner.identity import (
        RUNNER_ID_ENV_VAR,
        RUNNER_ISOLATE_SESSION_ENV_VAR,
        RUNNER_PARENT_PID_ENV_VAR,
        RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR,
        RUNNER_WORKSPACE_ENV_VAR,
        token_bound_runner_id,
    )

    binding_token = tunnel_token.strip() if tunnel_token is not None else None
    if tunnel_token is not None and not binding_token:
        raise click.ClickException("Runner tunnel binding token must not be empty")
    binding_token = binding_token or secrets.token_urlsafe(32)
    resolved_runner_id = runner_id.strip() if runner_id is not None else None
    if runner_id is not None and not resolved_runner_id:
        raise click.ClickException("Runner id must not be empty")
    if resolved_runner_id is None:
        # The runner sends the binding token in the tunnel header;
        # the server derives expected_runner_id from it via
        # token_bound_runner_id(). The path runner_id must match,
        # so we always derive from the binding token — not the
        # stable runner id, which is unrelated to the token.
        resolved_runner_id = token_bound_runner_id(binding_token)
    env = {
        **os.environ,
        **(extra_env or {}),
        "RUNNER_SERVER_URL": server_url,
        RUNNER_ID_ENV_VAR: resolved_runner_id,
        RUNNER_PARENT_PID_ENV_VAR: str(os.getpid()),
    }
    env[RUNNER_TUNNEL_BINDING_TOKEN_ENV_VAR] = binding_token
    if workspace_cwd is not None:
        env[RUNNER_WORKSPACE_ENV_VAR] = str(Path(workspace_cwd).expanduser().resolve())
    if isolate_session:
        env[RUNNER_ISOLATE_SESSION_ENV_VAR] = "1"
    if prewarm_spec_path is not None:
        env["RUNNER_PREWARM_SPEC_PATH"] = str(Path(prewarm_spec_path).expanduser().resolve())
    # Bound glibc allocator RSS in the runner (no-op off Linux). setdefault so
    # an explicit operator export in the parent env still wins.
    for _k, _v in _proc.malloc_tuning_env().items():
        env.setdefault(_k, _v)

    log_path: Path | None = None
    log_fh: BinaryIO | None = None
    if capture_logs:
        log_path, log_fh = open_process_log_file("runner", root=log_dir)
        env[PROCESS_LOG_FILE_ENV_VAR] = str(log_path)
    try:
        with child_logging_popen_kwargs(env) as logging_kwargs:
            runner_proc: subprocess.Popen[bytes] = subprocess.Popen(
                # This runner inherits the CLI's cwd, so -P is what stops a
                # checkout you launched from shadowing the installed omnigent
                # (the daemon and zygote spawns do the same). _entry re-adds the
                # cwd afterwards, keeping spec-declared local tools importable.
                [sys.executable, "-P", "-m", "omnigent.runner._entry"],
                env=env,
                stdout=log_fh,
                stderr=log_fh,
                **_proc.spawn_kwargs(),
                **logging_kwargs,
            )
    finally:
        if log_fh is not None:
            log_fh.close()
    if runner_proc.poll() is not None:
        from omnigent._runner_startup import format_runner_log_tail

        raise click.ClickException(
            f"Runner process exited early with code {runner_proc.returncode}."
            f"{format_runner_log_tail(log_path)}"
        )
    return _CliRunnerProcess(
        proc=runner_proc,
        runner_id=resolved_runner_id,
        tunnel_token=binding_token,
        log_path=log_path,
    )


def _stop_cli_runner_process(
    proc: subprocess.Popen[bytes],
    *,
    grace_timeout: float = 5.0,
) -> None:
    """Stop a runner subprocess started by :func:`_start_cli_runner_process`.

    :param proc: Runner subprocess handle to terminate.
    :param grace_timeout: Seconds to wait after SIGTERM before
        sending SIGKILL, e.g. ``5.0``.
    :returns: None.
    """
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=grace_timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()


def _adopt_cli_runner_process(proc: subprocess.Popen[bytes]) -> None:
    """Detach a runner from this CLI so it keeps running after CLI exit.

    Sends :data:`RUNNER_ADOPT_SIGNAL` (SIGUSR1, when available) so the
    runner cancels its parent-pid watchdog and survives the launching
    CLI's exit. Used when the user detaches from tmux: Claude and the
    runner stay alive and the web UI stays connected. A no-op if the
    runner has already exited, or if the platform has no adopt signal.

    :param proc: Runner subprocess handle to adopt.
    :returns: None.
    """
    from omnigent.runner.identity import RUNNER_ADOPT_SIGNAL

    if RUNNER_ADOPT_SIGNAL is None:
        return
    if proc.poll() is None:
        with contextlib.suppress(ProcessLookupError):
            proc.send_signal(RUNNER_ADOPT_SIGNAL)


@contextlib.contextmanager
def _bind_server_listener(host: str, port: int) -> Iterator[socket.socket]:
    """
    Bind and listen before app startup, retaining the socket until the server exits.

    Mirrors uvicorn's TCP bind shape closely enough for CLI preflight:
    IPv6 is selected when the host contains ``":"``, and
    ``SO_REUSEADDR`` is set before bind. Passing this socket to uvicorn
    avoids releasing the port during database and app initialization.

    :param host: Interface to bind, e.g. ``"127.0.0.1"``.
    :param port: TCP port to bind, e.g. ``6767``.
    :returns: The bound listener owned by this context manager.
    :raises click.ClickException: If the host/port cannot be bound.
    """
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(family=family, type=socket.SOCK_STREAM) as listener:
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind((host, port))
            # Match uvicorn's default backlog while making the port exclusive during startup.
            listener.listen(2048)
        except OSError as exc:
            reason = exc.strerror or str(exc)
            raise click.ClickException(
                f"Cannot start server on {host}:{port}: port is unavailable ({reason})."
            ) from exc
        yield listener


@cli.group("server", invoke_without_command=True)
@click.option(
    "--plane-child",
    is_flag=True,
    hidden=True,
    allow_from_autoenv=False,
    help="Internal: run a child started by the two-process supervisor.",
)
@click.option(
    "--two-process",
    is_flag=True,
    hidden=True,
    help="Advanced: supervise a session process and a project process.",
)
@click.option(
    "--plane",
    type=click.Choice(["all", "session", "project"]),
    default="all",
    hidden=True,
    help="Advanced: run only the session or project plane (default: all).",
)
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    help="Host to bind to.",
)
@click.option(
    "--port",
    "-p",
    default=_DEFAULT_LOCAL_PORT,
    show_default=True,
    type=int,
    help="Port to listen on.",
)
@click.option(
    "--listen-fd",
    type=int,
    default=None,
    hidden=True,
)
@click.option(
    "--database-uri",
    default=None,
    help="Database URI for stores.  [default: sqlite at <data-dir>/chat.db, "
    "machine-global so `server` and `run` share one admin]",
)
@click.option(
    "--conversation-database-uri",
    default=None,
    help="Database URI for the Agent Platform tables (conversations, items, labels). "
    "Defaults to --database-uri when not set (single-DB mode).",
)
@click.option(
    "--artifact-location",
    default=None,
    help="Path for artifact storage.  [default: <data-dir>/artifacts]",
)
@click.option(
    "--memory-backend",
    type=click.Choice(["sqlalchemy", "hindsight", "databricks"]),
    default=None,
    help="Long-term memory backend.  sqlalchemy stores memory in --database-uri; "
    "hindsight needs `omnigent[hindsight]` and a `memory.hindsight` config block; "
    "databricks needs `omnigent[databricks]` and a `memory.databricks` config block.  "
    "[default: sqlalchemy]",
)
@click.option(
    "--config",
    "-c",
    "config_path",
    type=click.Path(exists=True),
    default=None,
    help="Path to YAML config file.",
)
@click.option(
    "--execution-timeout",
    default=None,
    type=int,
    help="Max wall-clock seconds per agent execution.  [default: 7200]",
)
@click.option(
    "--agent",
    "agent_dirs",
    multiple=True,
    type=click.Path(exists=True),
    help=(
        "Pre-register an agent from a directory at startup. "
        "Can be repeated. If the agent name already exists, "
        "the bundle is replaced."
    ),
)
@click.option(
    "--open/--no-open",
    "auto_open",
    default=True,
    help=(
        "On first boot of accounts auth, open the magic-redeem URL in the "
        "user's browser so the web UI signs in without password entry. "
        "Default: --open. Pass --no-open for headless / SSH / Docker."
    ),
)
@click.option(
    "--admin-password",
    default=None,
    help=(
        "Set the first-run accounts admin password non-interactively "
        "(alternative to OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD). Only "
        "takes effect on the very first boot of a machine's accounts DB; "
        "ignored with a warning if an admin already exists."
    ),
)
@click.option(
    "--background",
    "background",
    is_flag=True,
    default=False,
    help=(
        "Spawn the server as a detached background process (the managed "
        "local server recorded in ~/.omnigent/local_server.pid) instead of "
        "running it in the foreground. Reuses a healthy background server if "
        "one is already up; otherwise spawns a detached one on a free "
        "loopback port and prints its URL."
    ),
)
@click.option(
    "--base-path",
    default=None,
    help=(
        "Public URL path prefix when serving behind a subpath reverse proxy, "
        "e.g. --base-path /proxy/6767 for code-server's port proxy "
        "(alternative to OMNIGENT_WEB_BASE_PATH). The Web UI prefixes its "
        "API/WebSocket/asset URLs with this, and the server accepts requests "
        "with or without the prefix. Default: served at the origin root."
    ),
)
@click.pass_context
def server(
    ctx: click.Context,
    plane_child: bool,
    two_process: bool,
    plane: str,
    host: str,
    port: int,
    listen_fd: int | None,
    database_uri: str | None,
    conversation_database_uri: str | None,
    artifact_location: str | None,
    memory_backend: str | None,
    config_path: str | None,
    execution_timeout: int | None,
    agent_dirs: tuple[str, ...],
    auto_open: bool,
    admin_password: str | None,
    background: bool,
    base_path: str | None,
) -> None:
    """Start the Omnigent server, or manage the background server.

    Bare ``omnigent server`` runs the server in the FOREGROUND (Ctrl-C to
    stop) — for deploys / Docker. Pass ``--background`` to spawn it as a
    detached background process instead (the managed local server that
    ``run`` / ``claude`` / ``codex`` reuse). Subcommands manage that
    background server: ``stop`` (stop it and the local host daemon),
    ``status`` (is it up?).

    :param host: Interface to bind, e.g. ``"127.0.0.1"``.
    :param ctx: Click invocation context used to tell whether
        ``--port`` came from the command line or from the default.
    :param two_process: Explicitly supervise one child for each plane.
    :param port: TCP port to listen on, e.g. ``6767``.
    :param database_uri: Optional database URI, e.g.
        ``"sqlite:///omnigent.db"``.
    :param artifact_location: Optional artifact location, e.g.
        ``"./artifacts"``.
    :param config_path: Optional YAML config file path.
    :param execution_timeout: Optional max agent execution seconds,
        e.g. ``7200``.
    :param agent_dirs: Agent directories or YAML files passed with
        ``--agent``.
    :param auto_open: Whether to open the magic-redeem URL in the
        user's browser on first boot of accounts mode. Translated
        into the ``OMNIGENT_ACCOUNTS_AUTO_OPEN`` env var so the
        lifespan startup hook (which actually fires the open after
        uvicorn binds) reads it without a kwarg threading change.
    :param admin_password: Optional first-run accounts admin password
        from ``--admin-password``, e.g. ``"hunter2"``. Folded into the
        ``OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD`` env var that
        bootstrap reads; ``None`` leaves the env var untouched.
    :param background: When True, spawn the server as a detached background
        process (the managed local server) instead of running it in the
        foreground.
    :param base_path: Optional public URL path prefix from ``--base-path``,
        e.g. ``"/proxy/6767"``. Folded into the ``OMNIGENT_WEB_BASE_PATH`` env
        var that ``create_app`` reads; ``None`` leaves the env var untouched.
    :returns: None.
    """
    if two_process and plane != "all":
        raise click.UsageError("--two-process cannot be combined with a non-all --plane.")
    if plane_child and (plane == "all" or two_process or background or ctx.invoked_subcommand):
        raise click.UsageError("--plane-child requires a foreground session or project plane.")
    if plane != "all" and (background or ctx.invoked_subcommand is not None):
        raise click.UsageError("A non-all --plane is supported only for a foreground server.")

    if ctx.invoked_subcommand is not None:
        # A subcommand (stop/status) handles this invocation; the body
        # below is the server path for the bare ``server`` group.
        return

    from omnigent.planes import supervisor

    child_transport = supervisor.consume_child_transport(supervised=plane_child)
    if child_transport is not None:
        supervisor.watch_parent(child_transport.parent_fd)
        database_uri = child_transport.database_uri or database_uri
        conversation_database_uri = (
            child_transport.conversation_database_uri or conversation_database_uri
        )
        artifact_location = child_transport.artifact_location or artifact_location
    # Socket binds use bare IPv6 addresses; URLs use brackets.
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]

    listener = None
    if listen_fd is not None and (two_process or not background):
        from omnigent.server_listener import inherited_server_listener

        listener = ctx.with_resource(inherited_server_listener(listen_fd))
        if listener.getsockname()[:2] != (host, port):
            raise click.UsageError("Inherited listener does not match --host and --port")
    # --base-path is sugar for OMNIGENT_WEB_BASE_PATH, which create_app reads.
    # An env var (not a create_app kwarg) so the same toggle reaches every
    # startup path (Docker entrypoint, canonical local server, e2e harness)
    # that builds the app outside this command. Assigned (not setdefault) so an
    # explicit flag wins over an inherited value and a --background reuse detects
    # the change. Folded in before the --background branch below so a detached
    # server (which spawns inheriting this process's environ) picks it up too.
    if base_path:
        os.environ["OMNIGENT_WEB_BASE_PATH"] = base_path

    pair_lease = None
    pair_sandbox_config = None
    resolved_configuration = None

    if plane == "project" and agent_dirs:
        raise click.UsageError("Agent registration is unavailable with --plane project")
    schema_kwargs: SchemaOptions = {"schema_policy": "verify"} if plane != "all" else {}

    if background:
        if memory_backend is not None:
            # The detached server is spawned without this command's options; it
            # reads memory.backend from the global config instead.
            raise click.UsageError(
                "--memory-backend can't be combined with --background: set memory.backend "
                f"in {_display_path(_effective_global_config_path())} instead."
            )
        # `omnigent server --background` is the canonical spelling for the
        # detached server; the deprecated ``server start`` alias routes to the
        # same helper so both spellings can never drift.
        _run_background_server(two_process=two_process)
        return

    port_source = ctx.get_parameter_source("port")
    port_was_explicit = port_source is click.core.ParameterSource.COMMANDLINE
    inherited_listener = child_transport.public_fd if child_transport is not None else None
    supervised_child = plane_child
    if listener is None and inherited_listener is not None:
        listener = ctx.with_resource(socket.socket(fileno=int(inherited_listener)))
    elif (
        listener is None
        and port_was_explicit
        and not two_process
        and not (supervised_child and plane == "project")
    ):
        listener = ctx.with_resource(_bind_server_listener(host, port))
        if port == 0:
            port = int(listener.getsockname()[1])

    # --admin-password is sugar for the INIT_ADMIN_PASSWORD env var that
    # bootstrap_admin already consumes — fold it in here so the rest of
    # the startup path has a single source. setdefault so an explicit
    # env var wins over the flag (consistent with "explicit env wins").
    # Whether it actually takes effect (vs. being ignored with a warning
    # because an admin already exists) is decided in bootstrap_admin.
    if admin_password:
        os.environ.setdefault("OMNIGENT_ACCOUNTS_INIT_ADMIN_PASSWORD", admin_password)

    # Translate --no-open into the env var the lifespan hook reads.
    # We use an env var rather than threading the flag through
    # create_app so the same toggle works for callers (Docker
    # entrypoint, future `omnigent run`) that build the app
    # outside this CLI command.
    os.environ["OMNIGENT_ACCOUNTS_AUTO_OPEN"] = "1" if auto_open else "0"

    # Unified local-server lifecycle — applies ONLY to a *bare* loopback
    # `omnigent server` (default port + default DB + artifacts), i.e.
    # THE canonical machine-global local server recorded in
    # ~/.omnigent/local_server.pid:
    #   - If a healthy one is already running (started here OR spawned by
    #     the `run`/`host` daemon), reuse it — print its URL and exit
    #     instead of starting a competing second server on the shared DB.
    #   - Otherwise prefer the requested port (default 6767), falling back
    #     to a free one if taken, and register ourselves in the pidfile so
    #     the daemon reuses THIS server. (See host/local_server.py.)
    #
    # An explicit --port / --database-uri / --artifact-location means "be a
    # DEDICATED server here" — the daemon's own spawn (ensure_local_omnigent_server)
    # and the e2e harness both do this. Such a server must bind its requested
    # port and must NOT consult or register in the shared pidfile, or it would
    # reuse/hijack the canonical server and exit without ever binding its port.
    # Likewise a non-loopback bind (`--host 0.0.0.0`, a real deploy) is exempt
    # and binds the exact port.
    _is_canonical_local_server = (
        plane == "all"
        and host in ("127.0.0.1", "localhost")
        and database_uri is None
        and artifact_location is None
        and not port_was_explicit
    )

    # Resolve auth defaults from the bind interface. MUST run before
    # create_auth_provider() below, which reads the vars this sets.
    # See _apply_bind_auth_defaults for the full decision matrix.
    _apply_bind_auth_defaults(host)

    # A local foreground start follows the normal health-only reuse rule.
    if two_process and not background:
        from omnigent.host.local_server import _local_data_dir

        if _is_canonical_local_server:
            pair_url = supervisor.reusable(_local_data_dir())
            if pair_url is not None:
                click.echo(f"A two-process server is already running at {pair_url} — reusing it.")
                return
        resolved_configuration = _resolve_server_configuration(
            config_path, database_uri, conversation_database_uri, artifact_location
        )
        from omnigent.server.managed_hosts import parse_sandbox_config

        try:
            pair_sandbox_config = parse_sandbox_config(
                resolved_configuration["cfg"].get("sandbox")
            )
        except ValueError as exc:
            raise click.ClickException(str(exc)) from exc
        pair_local = (
            _is_canonical_local_server or os.environ.get("OMNIGENT_PLANE_LOCAL_PAIR") == "1"
        )
        from omnigent.server.auth import resolve_auth_source

        if resolve_auth_source() == "accounts":
            from omnigent.server.accounts_secret import load_or_generate_cookie_secret

            cookie_root = (
                _local_data_dir() if pair_local else resolved_configuration["artifact_location"]
            )
            os.environ.setdefault(
                "OMNIGENT_ACCOUNTS_COOKIE_SECRET", load_or_generate_cookie_secret(cookie_root)
            )
        pair_signature = server_config_signature(two_process=True)
        pair_lease = ctx.with_resource(supervisor.PairLease(_local_data_dir(), pair_signature))

    if _is_canonical_local_server:
        from omnigent.host.local_server import (
            local_server_url_if_healthy,
            pick_local_port,
        )

        _existing = local_server_url_if_healthy()
        if _existing is not None and pair_lease is not None:
            raise click.ClickException(
                "A local server is already running with different settings. Stop it before "
                "starting the two-process server."
            )
        if _existing is not None:
            click.echo(
                f"A local server is already running at {_existing} — reusing it.\n"
                "Stop it first if you want to start a fresh one "
                "(or pass --server <url> to target a different server)."
            )
            return
        _picked = pick_local_port(port)
        if _picked != port:
            click.echo(
                f"  ⚠ port {port} is busy — using {_picked} instead.",
                err=True,
            )
        port = _picked

    # "localhost" is left to uvicorn, which binds both its IPv4 and IPv6 addresses.
    if listener is None and (
        pair_lease is not None or (_is_canonical_local_server and host == "127.0.0.1")
    ):
        listener = ctx.with_resource(_bind_server_listener(host, port))
        if port == 0:
            port = int(listener.getsockname()[1])

    import uvicorn
    import uvicorn.server

    from omnigent.server.app import _ensure_default_agents, create_app
    from omnigent.server.auth import create_auth_provider
    from omnigent.server.server_config import config_str_list
    from omnigent.stores.agent_store.sqlalchemy_store import SqlAlchemyAgentStore
    from omnigent.stores.comment_store.sqlalchemy_store import SqlAlchemyCommentStore
    from omnigent.stores.conversation_store.sqlalchemy_store import (
        SqlAlchemyConversationStore,
    )
    from omnigent.stores.file_store.sqlalchemy_store import SqlAlchemyFileStore
    from omnigent.stores.inbox_item_store.sqlalchemy_store import SqlAlchemyInboxItemStore
    from omnigent.stores.policy_store.sqlalchemy_store import SqlAlchemyPolicyStore
    from omnigent.stores.proactive_agent_settings_store import ProactiveAgentSettingsStore
    from omnigent.util.tunnel_limits import uvicorn_tunnel_kwargs

    if resolved_configuration is None:
        resolved_configuration = _resolve_server_configuration(
            config_path, database_uri, conversation_database_uri, artifact_location
        )
    cfg = resolved_configuration["cfg"]
    authority_id = resolved_configuration["authority_id"]
    server_config = resolved_configuration["server_config"]
    db_uri = resolved_configuration["database_uri"]
    conv_db_uri = resolved_configuration["conversation_database_uri"]
    art_loc = resolved_configuration["artifact_location"]

    # SQLite won't create the DB file's parent dir; do it before any store
    # connects, else a fresh <data_dir> (first run, or a cleared dir) fails
    # with "unable to open database file".
    _ensure_sqlite_parent_dir(db_uri)

    from omnigent.stores.permission_store.sqlalchemy_store import SqlAlchemyPermissionStore
    from omnigent.stores.project_store.sqlalchemy_store import SqlAlchemyProjectStore
    from omnigent.stores.scheduled_task_store.sqlalchemy_store import (
        SqlAlchemyScheduledTaskStore,
    )

    agent_store = SqlAlchemyAgentStore(db_uri, conv_db_uri, **schema_kwargs)
    file_store = SqlAlchemyFileStore(db_uri, **schema_kwargs)
    conversation_store = SqlAlchemyConversationStore(db_uri, conv_db_uri, **schema_kwargs)
    comment_store = SqlAlchemyCommentStore(db_uri, **schema_kwargs)
    inbox_item_store = SqlAlchemyInboxItemStore(db_uri, **schema_kwargs)
    proactive_agent_settings_store = ProactiveAgentSettingsStore(db_uri, **schema_kwargs)
    policy_store = SqlAlchemyPolicyStore(db_uri, **schema_kwargs)
    permission_store = SqlAlchemyPermissionStore(db_uri, **schema_kwargs)
    scheduled_task_store = SqlAlchemyScheduledTaskStore(db_uri, **schema_kwargs)
    project_store = SqlAlchemyProjectStore(db_uri, **schema_kwargs)
    preference_store = None
    if authority_id is not None:
        from omnigent.stores.preference_store.sqlalchemy_store import SqlAlchemyPreferenceStore

        preference_store = SqlAlchemyPreferenceStore(
            db_uri, authority_id=authority_id, **schema_kwargs
        )

    if pair_lease is not None:
        arguments = [
            "--host",
            host,
            "--port",
            str(port),
            "--database-uri",
            db_uri,
            "--artifact-location",
            str(art_loc),
        ]
        for flag, value in (
            ("--conversation-database-uri", conv_db_uri),
            ("--config", resolved_configuration["config_path"]),
            ("--memory-backend", memory_backend),
            ("--execution-timeout", execution_timeout),
        ):
            if value is not None:
                arguments.extend([flag, str(value)])
        for agent_dir in agent_dirs:
            arguments.extend(["--agent", agent_dir])
        if not auto_open:
            arguments.append("--no-open")
        supervisor.run_pair(
            pair_lease,
            arguments=arguments,
            host=host,
            port=port,
            listener=listener,
            canonical=_is_canonical_local_server,
            shutdown_drain_s=(
                pair_sandbox_config.shutdown_drain_s if pair_sandbox_config is not None else 0
            ),
        )
        return

    memory_store = _create_memory_store(memory_backend, db_uri, cfg.get("memory"), **schema_kwargs)
    artifact_store = _create_artifact_store(art_loc)
    from omnigent.stores.space_store.local import LocalSpaceStore

    space_location = _space_location(cfg, config_path)
    # With spaces off the store does no cleanup and touches nothing until a deleted account
    # notes its spaces' cleanup, which waits until spaces are on again.
    from omnigent.server.feature_flags import Feature, resolve_feature_flags

    space_store = LocalSpaceStore(
        space_location, maintain=resolve_feature_flags().enabled(Feature.SPACES)
    )

    # Initialize the runtime with store references so workflow code
    # can access them via getter functions (get_agent_cache(), etc.).
    from omnigent.runtime import init as init_runtime
    from omnigent.runtime.agent_cache import AgentCache
    from omnigent.runtime.caps import RuntimeCaps

    agent_cache = AgentCache(
        artifact_store=artifact_store,
        cache_dir=Path(art_loc) / ".cache",
    )
    # CLI flag > config file > RuntimeCaps default (7200s = 2 hours).
    # 7200 matches RuntimeCaps.execution_timeout default.
    effective_timeout = execution_timeout or cfg.get("execution_timeout") or 7200

    from omnigent.spec import parse_default_policies, parse_server_llm

    server_llm = parse_server_llm(cfg.get("llm"))

    routing_settings = parse_routing_settings(cfg.get("routing"))
    routing_backends = _build_routing_backends(cfg, server_llm, routing_settings)

    caps = RuntimeCaps(
        execution_timeout=int(effective_timeout),
        default_policies=parse_default_policies(cfg.get("policies")),
        llm=server_llm,
        # The primary stays the single "is routing configured" answer for every
        # legacy consumer; the pair is what a per-call selection reads.
        routing_client=routing_backends.any(),
        routing_backends=routing_backends,
        routing_settings=routing_settings,
        native_hook_allow_cache_seconds=_parse_native_hook_allow_cache_seconds(
            cfg.get("native_hook_allow_cache_seconds")
        ),
    )
    init_runtime(
        conversation_store=conversation_store,
        agent_store=agent_store,
        agent_cache=agent_cache,
        file_store=file_store,
        artifact_store=artifact_store,
        comment_store=comment_store,
        policy_store=policy_store,
        caps=caps,
    )

    # Initialize OpenTelemetry observability. No-op when
    # OTEL_EXPORTER_OTLP_ENDPOINT is unset; see
    # designs/OBSERVABILITY.md for the env var reference.
    from omnigent.runtime import telemetry

    telemetry.init("omni-server")

    # Read a pre-shared tunnel token from the environment if the
    # caller (e.g. _start_local_server) spawns the runner externally
    # and needs the server to accept exactly that runner's tunnel.
    # When unset the server accepts any token-bound runner
    # (runner_tunnel_tokens=None) — the standard posture for deployed
    # servers where runners authenticate via Databricks OAuth.
    _tunnel_token = os.environ.get("OMNIGENT_RUNNER_TUNNEL_TOKEN")
    _runner_tunnel_tokens: frozenset[str] | None = (
        frozenset({_tunnel_token}) if _tunnel_token else None
    )

    # Refresh built-ins first so explicit --agent bundles take precedence.
    suppressed_agent_names: frozenset[str] = frozenset()
    if agent_dirs:
        suppressed_agent_names = _ensure_default_agents(agent_store, artifact_store, agent_cache)
    for agent_dir in agent_dirs:
        agent_id = _preregister_agent(
            Path(agent_dir),
            agent_store,
            artifact_store,
            agent_cache,
        )
        # An explicit bundle is the operator's own agent, even under a packaged name.
        registered = agent_store.get(agent_id) if agent_id is not None else None
        if registered is not None:
            suppressed_agent_names -= {registered.name}

    from omnigent.stores.host_store import HostStore

    host_store = HostStore(db_uri, **schema_kwargs)

    # Managed sandbox hosts (host_type="managed" sessions): parse the
    # config's `sandbox:` section up front so an operator typo stops
    # startup instead of 502-ing the first managed session.
    from omnigent.server.managed_hosts import parse_sandbox_config

    try:
        sandbox_config = parse_sandbox_config(cfg.get("sandbox"))
    except ValueError as exc:
        raise click.ClickException(str(exc)) from exc

    # GitHub App integration (per-user "Connect GitHub"). Enabled only
    # when OMNIGENT_GITHUB_APP_* env supplies a client id/secret + a
    # resolvable redirect URI; otherwise both stay None and the feature
    # is inert (see docs/GITHUB_APP_SETUP.md).
    from omnigent.server.github_app import GitHubAppConfig

    github_config = GitHubAppConfig.from_env()
    github_store = None
    if github_config is not None:
        from omnigent.stores.credential_store import build_secret_cipher

        cipher = build_secret_cipher()
        if cipher is None:
            logging.getLogger(__name__).error(
                "GitHub App is configured but disabled: set OMNIGENT_CREDENTIAL_ENC_KEY "
                "(the credential store's encryption key) to enable it."
            )
        else:
            from omnigent.connections.github import GithubConnectionStore

            github_store = GithubConnectionStore(db_uri, cipher)

    # Databricks Connect (per-user OAuth U2M). Shares the credential store's
    # cipher; inert unless OMNIGENT_DATABRICKS_CLIENT_ID/_SECRET are set.
    from omnigent.server.databricks_app import DatabricksConfig

    databricks_config = DatabricksConfig.from_env()
    databricks_store = None
    if databricks_config is not None:
        from omnigent.stores.credential_store import build_secret_cipher

        dbx_cipher = build_secret_cipher()
        if dbx_cipher is None:
            logging.getLogger(__name__).error(
                "Databricks Connect is configured but disabled: set the credential "
                "store's KMS key (OMNIGENT_CREDENTIAL_KMS_KEY_ID) to enable it."
            )
        else:
            from omnigent.connections.databricks import DatabricksConnectionStore

            databricks_store = DatabricksConnectionStore(db_uri, dbx_cipher)

    from omnigent.server.mcp_registry import build_mcp_registry_from_env

    mcp_registry = build_mcp_registry_from_env(db_uri)

    # Accounts mode ergonomics: when accounts mode is selected
    # (OMNIGENT_AUTH_ENABLED=1 without OIDC config, or an explicit
    # OMNIGENT_AUTH_PROVIDER=accounts), supply sensible defaults
    # for the two vars they would otherwise have to set manually.
    # Both defaults respect operator overrides (setdefault, no
    # override clobber). We gate on the *resolved* selection (not
    # just "auth provider unset") so a bare header-mode local server
    # — the env-unset default — and an OIDC deploy don't mint accounts
    # secrets they never read.
    #
    # COOKIE_SECRET: persist in the artifact dir so sessions survive
    # restart. Operator-set value still wins for HA deploys.
    # BASE_URL: default to the CLI's bind+port so local dev "just
    # works". Docker / remote deploys behind a public domain still
    # set this explicitly.
    from omnigent.server.auth import resolve_auth_source

    if resolve_auth_source() == "accounts":
        from omnigent.server.accounts_secret import load_or_generate_cookie_secret

        os.environ.setdefault(
            "OMNIGENT_ACCOUNTS_COOKIE_SECRET",
            load_or_generate_cookie_secret(art_loc),
        )
        os.environ.setdefault(
            "OMNIGENT_ACCOUNTS_BASE_URL", f"http://{format_host_port(host, port)}"
        )

    auth_provider = create_auth_provider()

    # Accounts mode: construct the AccountStore (sibling to PermissionStore)
    # here and pass it to create_app explicitly. Any deploy that doesn't run
    # accounts (a hosted deployment) passes account_store=None and
    # the entire accounts surface stays inactive.
    account_store = None
    from omnigent.server.auth import UnifiedAuthProvider as _UAP

    if isinstance(auth_provider, _UAP) and auth_provider._source == "accounts":
        from omnigent.server.accounts_store import SqlAlchemyAccountStore

        account_store = SqlAlchemyAccountStore(db_uri, **schema_kwargs)

    from omnigent.process_logging import configure_process_logging, quiet_http_client_loggers

    server_log_path = configure_process_logging(
        "server",
        logger_names=("omnigent", "uvicorn", "uvicorn.error", "uvicorn.access"),
    )
    quiet_http_client_loggers()

    app = create_app(
        plane=plane,
        host_session_recovery=True,
        agent_store=agent_store,
        file_store=file_store,
        conversation_store=conversation_store,
        comment_store=comment_store,
        inbox_item_store=inbox_item_store,
        proactive_agent_settings_store=proactive_agent_settings_store,
        policy_store=policy_store,
        artifact_store=artifact_store,
        agent_cache=agent_cache,
        default_agents_seeded=bool(agent_dirs),
        suppressed_agent_names=suppressed_agent_names,
        runner_tunnel_tokens=_runner_tunnel_tokens,
        permission_store=permission_store,
        scheduled_task_store=scheduled_task_store,
        project_store=project_store,
        preference_store=preference_store,
        memory_store=memory_store,
        space_store=space_store,
        auth_provider=auth_provider,
        host_store=host_store,
        account_store=account_store,
        policy_modules=cfg.get("policy_modules"),
        debug_router_modules=config_str_list(cfg.get("debug_router_modules")),
        admins=config_str_list(cfg.get("admins")),
        allowed_domains=config_str_list(cfg.get("allowed_domains")),
        sandbox_config=sandbox_config,
        github_config=github_config,
        github_store=github_store,
        mcp_registry=mcp_registry,
        databricks_config=databricks_config,
        databricks_store=databricks_store,
        server_config=server_config,
    )

    click.echo(f"Starting omnigent server on {host}:{port}")
    click.echo(f"  database:  {_display_db_uri(db_uri)}")
    click.echo(f"  artifacts: {art_loc}")
    click.echo(f"  log:       {_display_path(server_log_path)}")

    # Warn loudly when the SPA bundle is absent: the server still boots
    # but serves an API-only JSON landing at "/", so the operator hits
    # http://host:port expecting the web UI and gets JSON with no clue
    # why. The bundle is Vite build output (not tracked in git); a dev
    # checkout that never ran `pnpm --filter web run build` has an empty
    # static dir.
    from omnigent.server.app import _WEB_UI_DIST

    if not (_WEB_UI_DIST / "index.html").is_file():
        click.echo(
            "  ⚠ web UI not built — serving API only. "
            "Run `pnpm install --frozen-lockfile --filter web && "
            "pnpm --filter web run build`, "
            "then restart (or install a release wheel/image).",
            err=True,
        )

    # Advertise this server in the shared pidfile so the run/host
    # daemon discovers and reuses it (loopback only). Cleared on exit so
    # a clean shutdown doesn't leave a stale record.
    if _is_canonical_local_server:
        from omnigent.host.local_server import (
            register_local_server,
        )

        # Stamp the same config signature host/run compute so they reuse
        # this foreground server instead of tearing it down on a spurious
        # sig mismatch.
        register_local_server(port)
    elif _needs_dedicated_server_record(host):
        from omnigent.host.local_server import register_dedicated_server

        register_dedicated_server(port)

    from omnigent.server.graceful_shutdown import (
        SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S,
        ShutdownSignalingServer,
    )

    _config = uvicorn.Config(
        app,
        host=host,
        port=port,
        log_config=_server_uvicorn_log_config(server_log_path),
        # Tunnel frame cap + protocol keepalive (30 s/90 s, not uvicorn's 20 s
        # default that drops a busy-but-healthy tunnel with 1011 — issue #1116).
        # Shared with the hosted launchers via ``uvicorn_tunnel_kwargs`` so they
        # cannot drift from ``omnigent server``.
        #
        # uvicorn's ws_ping_* is server-global (no per-route override), so this
        # 30 s/90 s budget also applies to the app's other WebSocket routes —
        # /v1/sessions/updates (browser stream) and .../terminals/{id}/attach.
        # Deliberate and acceptable: for an IDLE such socket the protocol
        # PING/PONG is the only half-open detector (the sessions-updates
        # heartbeat is a server->client send, and an idle terminal has no
        # traffic), so widening it means a dead idle browser/terminal socket is
        # reaped at worst ~120 s (30 s interval + 90 s timeout) instead of
        # ~40 s — a slightly later half-open cleanup (e.g. the out-of-process
        # terminal-attach proxy holds its runner socket + tmux child ~80 s
        # longer), bounded and eventually reaped, not a leak or correctness
        # change. The tunnels are the sockets that actually need the looser
        # budget (issue #1116).
        **uvicorn_tunnel_kwargs(),
        timeout_graceful_shutdown=SERVER_GRACEFUL_SHUTDOWN_TIMEOUT_S,
    )
    try:
        if supervised_child:
            import asyncio

            from omnigent.planes.listeners import serve

            assert child_transport is not None
            asyncio.run(serve(app, _config, plane, listener, child_transport))
            return
        server_instance = ShutdownSignalingServer(_config)
        if listener is not None:
            server_instance.run(sockets=[listener])
        else:
            server_instance.run()
    except KeyboardInterrupt:
        # uvicorn.run() swallows KeyboardInterrupt; match that behaviour so
        # a Ctrl-C exit doesn't print Click's "Aborted!" or exit non-zero.
        pass
    finally:
        if _is_canonical_local_server:
            from omnigent.host.local_server import clear_local_server_record

            clear_local_server_record()
        elif _needs_dedicated_server_record(host):
            from omnigent.host.local_server import clear_dedicated_server_record

            clear_dedicated_server_record()


def _stop_untracked_server_or_pair() -> int | None:
    """Use the pair's grace before falling back to the ordinary orphan sweep."""
    from omnigent.host.local_server import _local_data_dir
    from omnigent.planes.supervisor import PairSurvivors, stop_untracked_pair

    try:
        pid = stop_untracked_pair(_local_data_dir())
    except PairSurvivors as exc:
        click.echo(f"Warning: {exc.format_message()}", err=True)
        return None
    return pid if pid is not None else stop_untracked_local_server()


@dataclass(frozen=True)
class _StoppedLocalProcesses:
    """Which local processes a stop actually took down.

    ``base_path`` and ``frame_ancestors`` are the settings the stopped server
    was spawned with (``""`` when unset); the stop clears their sidecars, so a
    relaunch needs them carried. ``two_process`` marks a stopped server that
    ran as a supervised session/project pair. ``server_still_running`` flags a
    recorded server, or a pair process, that outlived the stop.
    """

    server: bool
    daemon: bool
    base_path: str = ""
    frame_ancestors: str = ""
    two_process: bool = False
    server_still_running: bool = False


def _stop_local_server_and_daemon(*, force: bool) -> _StoppedLocalProcesses:
    """Stop the background Omnigent server and the local host daemon that owns it.

    Stops the local-mode host daemon first (the daemon spawns its server
    once and never respawns it, so leaving it alive would only have it
    reconnect-flap against a dead server), then the detached Omnigent server
    recorded in ``~/.omnigent/local_server.pid``. Best-effort and
    idempotent — a missing daemon or server is a no-op.

    :param force: SIGKILL the daemon after the grace period if it does not
        exit on SIGTERM.
    :returns: ``server`` when the recorded server process (a two-process pair
        included, or an untracked one on the canonical port) was terminated;
        ``daemon`` when a local daemon this user owns was terminated. Stale or
        recycled records are dropped without counting, and a daemon that will
        not exit is reported.
    """
    from omnigent.host.local_server import _local_data_dir
    from omnigent.planes.supervisor import local_pair_has_live_process, local_pair_is_running

    local_record = _find_daemon_record(_LOCAL_DAEMON_MARKER)
    daemon = False
    if local_record is not None:
        try:
            _record_daemon_stop_requested(local_record, reason="local_server_stop", force=force)
            daemon = _terminate_daemon(local_record, force=force) == _STOP_TERMINATED
        except click.ClickException as exc:
            # A stubborn daemon shouldn't block stopping the server.
            click.echo(
                f"{exc.message} It keeps running the code it loaded until it is restarted.",
                err=True,
            )
    base_path = _read_local_server_base_path()
    frame_ancestors = _read_local_server_frame_ancestors()
    two_process = local_pair_is_running(_local_data_dir())
    server = stop_local_omnigent_server()
    still_running = False
    if not server:
        info = local_server_status()
        still_running = info.pid is not None and _pid_alive(info.pid)
        if still_running:
            click.echo(
                f"The background server (pid {info.pid}) did not exit and is still running; "
                "its record is kept so the next stop retries it.",
                err=True,
            )
    # Also catch an orphan on the canonical port whose pidfile was lost, so
    # `server stop` isn't blind to it (it reported "No background server is
    # running" while one was still listening on the default port).
    orphan_pid = _stop_untracked_server_or_pair()
    server = server or orphan_pid is not None
    # Pair processes that survived the stop keep its record.
    if not server and local_pair_has_live_process(_local_data_dir()):
        still_running = True
    return _StoppedLocalProcesses(
        server=server,
        daemon=daemon,
        base_path=base_path,
        frame_ancestors=frame_ancestors,
        two_process=two_process and server,
        server_still_running=still_running,
    )


def _run_background_server(*, two_process: bool = False) -> None:
    """Ensure (or reuse) the managed detached local server and report it.

    The shared body of ``omnigent server --background`` and its deprecated
    ``omnigent server start`` alias: spawn the detached managed server (or
    adopt a healthy one that is already up) and return immediately instead of
    running uvicorn in-process.

    :returns: None.
    """
    startup = ensure_local_omnigent_server(two_process=two_process)
    verb = (
        "Started background server at"
        if startup.spawned
        else "Background server already running at"
    )
    click.echo(f"{verb} {startup.url}")
    # Surface the exact log file so a detached server isn't a black box —
    # this is otherwise the only signal the detached path ever emits.
    # Known for a spawned server and (via the log-path sidecar) for a
    # reused one too; absent only for a foreground `omnigent server` whose
    # logs stream to its own terminal.
    if startup.log_path is not None:
        click.echo(f"  log: {_display_path(startup.log_path)}")


@server.command("start", hidden=True)
def server_start() -> None:
    """Deprecated alias for ``omnigent server --background``.

    Removed in v0.7.0 by #3105 and restored here for compatibility: the
    desktop app ships on its own update channel, so a client built before
    v0.7.0 still shells out to ``omni server start`` and hard-failed with
    ``No such command 'start'`` against a newer CLI (#3578). Hidden from
    ``--help`` (the flag is the documented spelling) and warns on stderr so
    interactive users migrate, while the desktop's stdout parsing — which
    reads the URL line — keeps working unchanged.

    :returns: None.
    """
    click.echo(
        f"omnigent: `server start` is deprecated; use `{cli_invocation()} server --background`.",
        err=True,
    )
    _run_background_server()


@server.command("stop")
@click.option(
    "--force",
    is_flag=True,
    help="SIGKILL the local host daemon if it does not exit on SIGTERM.",
)
def server_stop(force: bool) -> None:
    """Stop the background Omnigent server and the local host daemon.

    Stops the local host daemon first, then the detached server recorded
    in ``~/.omnigent/local_server.pid`` — its web UI and sessions become
    unreachable. To stop hosting but KEEP the server up, use
    ``omnigent host stop``; to stop everything, use ``omnigent stop``.

    :param force: SIGKILL the local host daemon after the grace period if it
        does not exit on SIGTERM.
    :returns: None.
    """
    stopped = _stop_local_server_and_daemon(force=force)
    if stopped.server:
        click.echo("Stopped the background server.")
    elif not stopped.server_still_running:
        click.echo("No background server is running.")


@server.command("status")
@click.option("--json", "json_output", is_flag=True, help="Emit JSON.")
def server_status(json_output: bool) -> None:
    """Show whether the background Omnigent server is running.

    Reports the recorded pid/port, URL, live-session count, and whether a
    local host daemon is attached. Reads ``~/.omnigent/local_server.pid``
    and probes ``/health``.

    :param json_output: Emit machine-readable JSON instead of text.
    :returns: None.
    """
    info = local_server_status()
    daemon_attached = _find_daemon_record(_LOCAL_DAEMON_MARKER) is not None
    sessions: int | None = None
    if info.running and info.url is not None:
        # Session count crosses the HTTP boundary; a transient failure
        # shouldn't break `status`, so leave the count unknown instead.
        with contextlib.suppress(click.ClickException):
            pages = _fetch_session_pages(base_url=info.url, connected_only=True)
            sessions = len(pages.sessions)
    if json_output:
        click.echo(
            json.dumps(
                {
                    "running": info.running,
                    "pid": info.pid,
                    "port": info.port,
                    "url": info.url,
                    "log_path": str(info.log_path) if info.log_path else None,
                    "live_sessions": sessions,
                    "daemon_attached": daemon_attached,
                },
                indent=2,
            )
        )
        return
    if not info.running:
        click.echo("Background server: not running.")
        return
    click.echo(f"Background server: running at {info.url} (pid {info.pid}, port {info.port})")
    if info.log_path is not None:
        click.echo(f"  log: {_display_path(info.log_path)}")
    if sessions is not None:
        click.echo(f"  live sessions: {sessions}")
    click.echo(f"  host daemon attached: {'yes' if daemon_attached else 'no'}")


@cli.command("start")
@click.option("--server", default=None, help="Omnigent server URL to host on.")
@click.option(
    "--no-open",
    is_flag=True,
    envvar="OMNIGENT_HOST_NO_OPEN",
    show_envvar=True,
    help="Skip opening the host web UI in a browser. Sign-in may still open a browser.",
)
@click.option(
    "--open-in-desktop",
    is_flag=True,
    envvar="OMNIGENT_HOST_OPEN_IN_DESKTOP",
    show_envvar=True,
    help="Open the host web UI in the Omnigent desktop app instead of a browser.",
)
@click.option(
    "--non-interactive",
    "non_interactive",
    is_flag=True,
    default=False,
    help=(
        "Never prompt for sign-in. When the server requires auth and you "
        f"are not logged in, fail with the `{cli_invocation()} login` hint instead of "
        "launching the browser login flow. Use this in scripts and CI."
    ),
)
def start(server: str | None, no_open: bool, open_in_desktop: bool, non_interactive: bool) -> None:
    """Start Omnigent on this machine, in the background.

    The on switch, and the counterpart of ``omnigent stop``: brings up the
    local server (web UI / history) and registers this machine as a host, then
    returns. With a configured or explicit ``--server`` it hosts on that server
    instead, and no local server is started.

    An alias of ``omnigent host --background`` — reach for that spelling when
    a script wants the host lifecycle by name (``omnigent host status`` /
    ``omnigent host stop``). Sign-in happens here, in your terminal, before the
    daemon detaches.

    :param server: Omnigent server URL to host on, e.g.
        ``"https://example.databricksapps.com"``. ``None`` falls back to
        config; empty string forces local mode.
    :param no_open: When ``True``, skip automatically opening the host web UI.
    :param open_in_desktop: When ``True``, open the host web UI in the desktop
        app instead of a browser.
    :param non_interactive: When ``True``, never launch the browser login for
        an un-authed remote server — fail with the ``omnigent login`` hint
        instead.
    :returns: None.
    """
    _run_background_host(
        _resolve_host_server(server),
        stop_command=f"{cli_invocation()} stop",
        non_interactive=non_interactive,
        no_open=no_open,
        open_in_desktop=open_in_desktop,
    )


@cli.command("stop")
@click.option(
    "--force",
    is_flag=True,
    help="Continue past failures and SIGKILL daemons that do not exit on SIGTERM.",
)
def stop(force: bool) -> None:
    """Stop everything Omnigent is running on this machine.

    The off switch, and the counterpart of ``omnigent start``: stops every host
    daemon (local and remote-targeted) and the detached background server.
    Runners are reaped when their daemon exits. To stop only hosting while
    keeping the local server (web UI / history) up, use ``omnigent host stop``
    instead.

    :param force: Continue past individual failures and SIGKILL daemons that
        do not exit on SIGTERM.
    :returns: None.
    """
    stopped = 0
    failures: list[str] = []
    for record in _list_daemon_records():
        # Terminating the daemon reaps its runners (orphan-watchdog), so the
        # off-switch doesn't need the graceful per-session HTTP stop that
        # `host stop` does — that keeps teardown quiet and dependency-free.
        try:
            _record_daemon_stop_requested(record, reason="stop", force=force)
            _terminate_daemon(record, force=force)
            stopped += 1
        except click.ClickException as exc:
            failures.append(exc.message)
    server_was_running = local_server_url_if_healthy() is not None
    stop_local_omnigent_server()
    # Sweep the canonical port for an orphaned server the pidfile lost track
    # of (a torn/cleared record, or a respawn that landed elsewhere). Without
    # this, that server survives the off-switch — the exact "I ran stop and a
    # server is still on the default port" symptom.
    orphan_pid = _stop_untracked_server_or_pair()

    parts: list[str] = []
    if stopped:
        parts.append(f"{stopped} daemon(s)")
    if server_was_running:
        parts.append("the background server")
    if orphan_pid is not None:
        parts.append(f"an untracked server on :{_DEFAULT_LOCAL_PORT} (pid {orphan_pid})")
    if parts:
        click.echo("Stopped " + " and ".join(parts) + ".")
    else:
        click.echo("Nothing to stop.")
    if failures:
        raise click.ClickException("; ".join(failures) + " — retry with --force.")


def _uninstall_script_path() -> Path:
    """Return an executable uninstall script path for source and wheel installs."""
    repo_script = Path(__file__).resolve().parent.parent / "scripts" / "uninstall_oss.sh"
    if repo_script.exists():
        return repo_script
    try:
        resource = resources.files("omnigent.resources.scripts").joinpath("uninstall_oss.sh")
    except ModuleNotFoundError as exc:
        raise click.ClickException("uninstall script is missing from this installation") from exc
    with resources.as_file(resource) as path:
        if path.exists():
            temp_dir = Path(tempfile.mkdtemp(prefix="omnigent-uninstall-"))
            temp_path = temp_dir / "uninstall_oss.sh"
            shutil.copy2(path, temp_path)
            temp_path.chmod(0o700)
            return temp_path
    raise click.ClickException("uninstall script is missing from this installation")


def _write_uninstall_manifest(ledger: InstallLedger) -> Path:
    """Write the ledger fields the POSIX uninstaller needs as tab records."""
    fd, manifest_name = tempfile.mkstemp(prefix="omnigent-uninstall-ledger-", suffix=".tsv")
    manifest = Path(manifest_name)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        for profile in ledger.entries.profiles:
            handle.write(
                "\t".join(
                    [
                        "profile_block",
                        profile.path,
                        profile.block_sha256 or "",
                        profile.source,
                        profile.confidence,
                    ]
                )
                + "\n"
            )
        for config in ledger.entries.injected_external_config:
            handle.write(
                "\t".join(
                    [
                        "external_config",
                        config.path,
                        config.marker,
                        config.format,
                        config.block_sha256 or "",
                        config.source,
                        config.confidence,
                    ]
                )
                + "\n"
            )
        for launch_agent in ledger.entries.launch_agents:
            handle.write(
                "\t".join(
                    [
                        "launch_agent",
                        launch_agent.kind,
                        launch_agent.path,
                        launch_agent.label,
                        launch_agent.source,
                        launch_agent.confidence,
                    ]
                )
                + "\n"
            )
    manifest.chmod(0o600)
    return manifest


def _maybe_fast_backfill_install_ledger(argv: Sequence[str]) -> None:
    """Create a cheap backfill ledger on first user-facing CLI run."""
    if argv[0] in {"--help", "-h", "--version", "version", "_internal", "uninstall"}:
        return
    with contextlib.suppress(Exception):
        from omnigent.install_ledger import backfill_install_ledger

        backfill_install_ledger(deep=False, apply=True)


@cli.group("_internal", hidden=True)
def _internal() -> None:
    """Hidden commands used by installer scripts."""


@_internal.command("write-ledger")
@click.option("--from-env", "from_env", is_flag=True, required=True)
def _internal_write_ledger(from_env: bool) -> None:
    """Write install_ledger.json from installer-observed environment."""
    del from_env
    from omnigent.install_ledger import ledger_path, write_install_ledger_from_env

    ledger = write_install_ledger_from_env()
    click.echo(json.dumps({"path": str(ledger_path()), "source": ledger.ledger_source}))


@cli.group("extensions")
def extensions_cli() -> None:
    """Inspect extensions installed in this Python environment."""


@extensions_cli.command("list")
def extensions_list() -> None:
    """List accepted extensions without resolving browser assets."""
    from omnigent.extensions import plugin_state

    state = plugin_state()
    if not state.manifests:
        click.echo("No extensions installed.")
    for manifest in state.manifests:
        click.echo(f"{manifest.id}\t{manifest.version}\t{manifest.display_name}")
    if state.load_errors:
        click.echo(f"{len(state.load_errors)} rejected extension entry point(s)", err=True)


@extensions_cli.command("doctor")
@click.argument("extension_id")
def extensions_doctor(extension_id: str) -> None:
    """Validate one extension manifest and its packaged browser bundle."""
    from omnigent.extensions import plugin_state
    from omnigent.extensions.assets import (
        ExtensionAssetError,
        parse_dev_bundle_overrides,
        resolve_bundle,
    )

    state = plugin_state()
    manifest = state.get(extension_id)
    if manifest is None:
        # A rejected manifest never reaches the catalog; its entry point key
        # (``<distribution>:<name>``) and error are all that is left of it.
        needle = extension_id.lower().replace(".", "-").replace("_", "-")
        rejected = {
            entry_point: error
            for entry_point, error in state.load_errors.items()
            if needle in entry_point.lower().replace("_", "-") or extension_id in error
        }
        for entry_point, error in rejected.items():
            click.echo(f"rejected {entry_point}: {error}", err=True)
        if rejected:
            raise click.ClickException(f"Extension {extension_id!r} was rejected while loading")
        raise click.ClickException(f"Extension {extension_id!r} is not installed or was rejected")
    raw_overrides = os.environ.get("OMNIGENT_EXTENSION_DEV_BUNDLES", "").strip()
    try:
        overrides = parse_dev_bundle_overrides(raw_overrides) if raw_overrides else {}
    except ExtensionAssetError as exc:
        raise click.ClickException(f"Invalid development bundle override: {exc}") from exc
    click.echo(f"id: {manifest.id}")
    click.echo(f"distribution: {manifest.distribution} {manifest.version}")
    click.echo(f"extension API: {manifest.extension_api}")
    if manifest.entrypoints.browser is None:
        click.echo("browser bundle: not declared")
        return
    override = overrides.get(extension_id)
    try:
        bundle = resolve_bundle(
            manifest,
            package=None if override is not None else state.asset_package(extension_id),
            root_override=override,
        )
    except ExtensionAssetError as exc:
        raise click.ClickException(f"Browser bundle unresolved: {exc}") from exc
    suffix = " (development override)" if override is not None else ""
    click.echo(f"browser bundle: ok ({bundle.digest}){suffix}")


@extensions_cli.command("check")
@click.argument(
    "project_dir",
    default=".",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
)
def extensions_check(project_dir: Path) -> None:
    """Check an extension's source tree before installing it.

    Imports each entry point PROJECT_DIR's pyproject.toml declares, validates
    its manifest against the project metadata, and resolves its browser bundle,
    as the server does at startup. Runs the project's own code.
    """
    from omnigent.cli_diagnostics import SUPPRESS_RECOVERY_HINT_ATTR
    from omnigent.extensions import check_extension_project
    from omnigent.extensions.assets import ExtensionAssetError

    def failure(message: str) -> click.ClickException:
        # A failed check is the project's to fix; the stale-host hint can't help.
        error = click.ClickException(message)
        setattr(error, SUPPRESS_RECOVERY_HINT_ATTR, True)
        return error

    try:
        results = check_extension_project(project_dir.resolve())
    except ExtensionAssetError as exc:
        raise failure(str(exc)) from exc
    for result in results:
        if result.error is not None:
            click.echo(f"rejected {result.entry_point}: {result.error}", err=True)
            continue
        assert result.manifest is not None
        bundle = "not declared" if result.bundle is None else f"ok ({result.bundle.digest})"
        click.echo(f"ok {result.manifest.id} {result.manifest.version}: browser bundle {bundle}")
    failed = sum(result.error is not None for result in results)
    if failed:
        raise failure(f"{failed} of {len(results)} extension entry point(s) failed")


@cli.command("diagnose")
@click.option(
    "--server",
    default=None,
    help=(
        "Trusted server URL to read the server version and auth mode from "
        "(GET /v1/info). Stored/ambient credentials may be attached to the "
        "request, so point it only at a server you trust."
    ),
)
@click.option("--json", "json_output", is_flag=True, help="Emit JSON.")
def diagnose(server: str | None, json_output: bool) -> None:
    """Print a read-only environment snapshot for bug reports.

    Reports the CLI version, OS/Python, and the server auth mode. Pass
    ``--server <url>`` to also read the server version and its real auth mode
    (so version skew between CLI and server is visible). The output contains no
    secrets — safe to paste into an issue. ``--server`` should point only at a
    server you trust: reaching a managed server may attach your stored/ambient
    credentials to the request (the same behavior as ``session export`` / ``run
    --server``).
    """
    from omnigent.diagnostics import collect_snapshot

    # Resolve a server URL the same way `session export` does: explicit flag,
    # else the configured server; leave unset (local-only) when neither exists.
    resolved = _resolve_attach_server(server, _load_effective_config().get("server"))
    snap = collect_snapshot(server_url=resolved)

    if json_output:
        click.echo(json.dumps(snap, indent=2, sort_keys=True))
        return

    click.echo(f"cli     {snap['cli_version']}")
    server_line = snap["server_version"] or (
        "(pass --server to report)" if snap["server_url"] is None else "(unreachable)"
    )
    click.echo(f"server  {server_line}")
    # Human view shows the display form; the --json view keeps the wire URL.
    click.echo(f"url     {_host_display_url(snap['server_url']) or '(none)'}")
    click.echo(f"auth    {snap['auth_source']} ({snap['auth_source_origin']})")
    click.echo(f"os      {snap['os']}")
    click.echo(f"python  {snap['python']}")


@cli.command("doctor")
@click.option("--migrate-ledger", is_flag=True, help="Backfill install_ledger metadata.")
@click.option("--deep", is_flag=True, help="Use package-manager and PATH probes.")
@click.option("--apply", "apply_changes", is_flag=True, help="Write the backfilled ledger.")
@click.option("--json", "json_output", is_flag=True, help="Emit JSON.")
def doctor(
    migrate_ledger: bool,
    deep: bool,
    apply_changes: bool,
    json_output: bool,
) -> None:
    """Run maintenance checks and one-off migrations."""
    if not migrate_ledger:
        raise click.UsageError("Pass --migrate-ledger to run the install ledger migration.")
    from omnigent.install_ledger import backfill_install_ledger, backfill_ledger_path

    ledger = backfill_install_ledger(deep=deep, apply=apply_changes)
    payload = {
        "applied": apply_changes and ledger is not None,
        "path": str(backfill_ledger_path()),
        "ledger": ledger.to_dict() if ledger is not None else None,
    }
    if json_output:
        click.echo(json.dumps(payload, indent=2, sort_keys=True))
    elif ledger is None:
        click.echo("No Omnigent install detected; no ledger written.")
    elif apply_changes:
        click.echo(f"Wrote backfill ledger to {backfill_ledger_path()}.")
    else:
        click.echo(json.dumps(ledger.to_dict(), indent=2, sort_keys=True))


@cli.command("uninstall")
@click.argument(
    "targets",
    nargs=-1,
    type=click.Choice(["cli", "state", "desktop-data", "all"]),
)
@click.option("--purge", is_flag=True, help="Remove state data after writing a backup.")
@click.option("--purge-workspace", is_flag=True, help="Also remove ~/omnigent with --purge.")
@click.option("--dry-run", is_flag=True, help="Print planned actions only.")
@click.option("--yes", is_flag=True, help="Run non-interactively for auto-removable artifacts.")
@click.option("--json", "json_output", is_flag=True, help="Emit JSON.")
@click.option("--force", is_flag=True, help="Force stubborn processes and tamper refusals.")
@click.option("--modify-external-config", is_flag=True, help="Allow third-party config edits.")
@click.option("--no-backup", is_flag=True, help="Skip purge backup creation.")
@click.option("--assume-inferred", is_flag=True, help="Act on inferred entries when gated.")
def uninstall(
    targets: tuple[str, ...],
    purge: bool,
    purge_workspace: bool,
    dry_run: bool,
    yes: bool,
    json_output: bool,
    force: bool,
    modify_external_config: bool,
    no_backup: bool,
    assume_inferred: bool,
) -> None:
    """Uninstall Omnigent from this machine."""
    from omnigent.install_ledger import resolve_uninstall_ledger

    ledger = resolve_uninstall_ledger()
    destructive_flag = any(
        (
            purge,
            purge_workspace,
            yes,
            force,
            modify_external_config,
            no_backup,
            assume_inferred,
        )
    )
    effective_dry_run = dry_run or not destructive_flag
    if ledger is None:
        if json_output:
            click.echo(
                json.dumps(
                    {
                        "schema_version": 1,
                        "dry_run": effective_dry_run,
                        "ledger_source": None,
                        "actions": [],
                        "backups": [],
                        "summary": {"done": 0, "skipped": 0, "failed": 0, "reported": 0},
                        "exit_code": 3,
                        "error": "no Omnigent install detected",
                    },
                    indent=2,
                )
            )
            raise SystemExit(3)
        click.echo("No Omnigent install detected; nothing to uninstall.", err=True)
        raise SystemExit(3)

    script_path = _uninstall_script_path()
    args = [str(script_path)]
    args.extend(targets)
    for enabled, flag in (
        (purge, "--purge"),
        (purge_workspace, "--purge-workspace"),
        (effective_dry_run, "--dry-run"),
        (yes, "--yes"),
        (json_output, "--json"),
        (force, "--force"),
        (modify_external_config, "--modify-external-config"),
        (no_backup, "--no-backup"),
        (assume_inferred, "--assume-inferred"),
    ):
        if enabled:
            args.append(flag)
    env = os.environ.copy()
    env["OMNIGENT_UNINSTALL_LEDGER_SOURCE"] = ledger.ledger_source
    manifest = _write_uninstall_manifest(ledger)
    env["OMNIGENT_UNINSTALL_LEDGER_MANIFEST"] = str(manifest)
    try:
        result = subprocess.run(args, env=env, check=False)
    finally:
        with contextlib.suppress(OSError):
            manifest.unlink()
        if (
            script_path.name == "uninstall_oss.sh"
            and script_path.parent.name.startswith("omnigent-uninstall-")
            and script_path.parent.parent == Path(tempfile.gettempdir())
        ):
            shutil.rmtree(script_path.parent, ignore_errors=True)
    raise SystemExit(result.returncode)


def _count_running_sessions(base_url: str) -> int:
    """Count sessions actively running a turn on the local server.

    Gates on the session-list ``status`` field (``"running"`` — a runner
    mid-turn, or with a still-running sub-agent), NOT mere connectedness:
    an idle session keeps its host/runner connection open indefinitely, so
    counting connected sessions would make the drain wait forever for
    sessions that aren't doing any work. Only ``"running"`` sessions hold
    in-flight work an upgrade should avoid interrupting.

    A transient HTTP failure is treated as "none running" rather than
    blocking the upgrade — the server's own graceful shutdown still drains
    any runner that happens to be mid-turn.

    :param base_url: Local server base URL, e.g. ``"http://127.0.0.1:6767"``.
    :returns: Number of sessions with ``status == "running"``, or ``0`` on
        a query failure.
    """
    with contextlib.suppress(click.ClickException):
        pages = _fetch_session_pages(base_url=base_url, connected_only=True)
        return sum(1 for session in pages.sessions if session.get("status") == "running")
    return 0


def _wait_for_running_sessions(count_running: Callable[[], int], *, force_hint: str) -> None:
    """Block until ``count_running`` reports no session mid-turn.

    Polls every :data:`_UPGRADE_DRAIN_POLL_S` seconds and re-prints the count
    whenever it changes; ``Ctrl-C`` aborts the wait (and the caller) cleanly.

    :param count_running: Returns how many sessions are still running a turn.
    :param force_hint: How to skip the wait, e.g.
        ``"re-run with --force to stop them now"``.
    """
    count = count_running()
    if count == 0:
        return
    click.echo(
        f"Waiting for {count} running session(s) to finish — press Ctrl-C to "
        f"abort, or {force_hint}."
    )
    last = count
    while True:
        time.sleep(_UPGRADE_DRAIN_POLL_S)
        count = count_running()
        if count == 0:
            return
        if count != last:
            click.echo(f"  {count} session(s) still running…")
            last = count


def _wait_for_local_sessions_to_drain() -> None:
    """Block until no local session is actively running a turn.

    Used by ``omni upgrade`` (without ``--force``) so an upgrade never
    yanks a running agent turn. Waits only on sessions whose status is
    ``"running"`` (see :func:`_count_running_sessions`) — idle-but-connected
    sessions do not hold it up. Returns immediately when the server is down
    or already idle.
    """

    def _count() -> int:
        info = local_server_status()
        if not (info.running and info.url is not None):
            return 0
        return _count_running_sessions(info.url)

    _wait_for_running_sessions(_count, force_hint="re-run with --force to stop them now")


def _count_running_daemon_sessions(record: _HostDaemonRecord) -> int:
    """Count a daemon's sessions that are running a turn.

    A failed session listing counts as none, so an unreachable server never
    blocks the caller, matching :func:`_count_running_sessions`.

    :param record: Daemon record whose host-bound sessions are counted.
    :returns: Number of sessions with ``status == "running"``.
    """
    result = _sessions_for_daemon(record, connected_only=True)
    if result.error is not None:
        return 0
    return sum(1 for session in result.sessions if session.get("status") == "running")


def _drain_and_stop_local_server(*, force: bool) -> _StoppedLocalProcesses:
    """Drain (or force-stop) the local server + daemon before an upgrade.

    Shared by every ``omni upgrade`` path: the running process must stop
    serving BEFORE its code is swapped, so it never serves half-upgraded
    modules. The result tells :func:`_restart_local_processes_after_upgrade`
    what to bring back once the installer has run.

    :param force: When ``False``, wait for in-flight sessions to drain first;
        when ``True``, stop them immediately.
    :returns: What :func:`_stop_local_server_and_daemon` actually stopped.
    """
    if not force:
        _wait_for_local_sessions_to_drain()
    try:
        stopped = _stop_local_server_and_daemon(force=force)
    except KeyboardInterrupt:
        click.echo(
            "Stop interrupted; the background server and host daemon may be down. "
            f'Run `{cli_invocation()} start --server ""` to bring them back.',
            err=True,
        )
        raise
    if stopped.server:
        click.echo("Stopped the background server before upgrading.")
    return stopped


def _restart_commands(stopped: _StoppedLocalProcesses) -> list[tuple[list[str], str]]:
    """The CLI arguments that bring back what the upgrade stopped, with their hint form."""
    commands: list[tuple[list[str], str]] = []
    if stopped.two_process:
        # A restarted daemon reuses a healthy pair, so the pair comes back first.
        commands.append(
            (["server", "--background", "--two-process"], "server --background --two-process")
        )
    if stopped.daemon:
        commands.append(
            (["start", "--server", "", "--no-open", "--non-interactive"], 'start --server ""')
        )
    elif stopped.server and not stopped.two_process:
        commands.append((["server", "--background"], "server --background"))
    return commands


def _manual_restart_command(stopped: _StoppedLocalProcesses) -> str:
    """The command that brings back what the upgrade stopped, for user hints."""
    return " && ".join(f"{cli_invocation()} {shown}" for _, shown in _restart_commands(stopped))


def _restarted_processes_label(stopped: _StoppedLocalProcesses) -> str:
    return "the host daemon and background server" if stopped.daemon else "the background server"


def _restart_hint(stopped: _StoppedLocalProcesses) -> str:
    pronoun = "them" if stopped.daemon else "it"
    return f"Run `{_manual_restart_command(stopped)}` to bring {pronoun} back."


def _restart_local_processes_after_upgrade(stopped: _StoppedLocalProcesses) -> None:
    """Bring back the background server / host daemon an upgrade stopped.

    Relaunches ``start`` (or ``server --background`` when no local daemon was
    hosting, preceded by ``server --background --two-process`` for a stopped
    pair) in a fresh interpreter: this process still has the pre-upgrade
    package imported, while a new ``sys.executable`` loads the install now on
    disk, so the restarted processes run the upgraded code. Best-effort: a
    failed restart prints the manual command instead of failing the upgrade.

    :param stopped: What :func:`_drain_and_stop_local_server` found running.
    """
    commands = _restart_commands(stopped)
    if not commands:
        return
    what = _restarted_processes_label(stopped)
    hint = _restart_hint(stopped)
    if not sys.executable:
        click.echo(f"Could not restart {what}. {hint}", err=True)
        return
    click.echo(f"Restarting {what}…")
    env = {**os.environ, "OMNIGENT_NO_UPDATE_CHECK": "1"}
    # The stop cleared these sidecars; an explicit shell setting still wins.
    if stopped.base_path:
        env.setdefault("OMNIGENT_WEB_BASE_PATH", stopped.base_path)
    if stopped.frame_ancestors:
        env.setdefault("OMNIGENT_FRAME_ANCESTORS", stopped.frame_ancestors)
    for args, _hint_form in commands:
        try:
            code = subprocess.run(
                [sys.executable, "-P", "-m", "omnigent.cli", *args],
                env=env,
                stdin=subprocess.DEVNULL,
                check=False,
            ).returncode
        except OSError as exc:
            click.echo(f"Could not launch the restart command ({exc}). {hint}", err=True)
            return
        if code != 0:
            click.echo(f"Could not restart {what} (exit status {code}). {hint}", err=True)
            return


@contextlib.contextmanager
def _local_server_stopped_for_upgrade(*, force: bool, restart: bool) -> Iterator[None]:
    """Stop the local server + daemon around an installer run, then bring them back.

    The restart is also attempted when the installer fails or no-ops, so a
    previous install that is still usable keeps hosting rather than staying
    down until the user notices (a destroyed install just yields the manual
    command). A Ctrl-C mid-install is the exception: the tree may be
    half-swapped, so only the manual command is printed.

    :param force: Stop in-flight sessions immediately instead of draining.
    :param restart: Relaunch what was stopped once the installer has run.
        ``False`` leaves it stopped and prints the manual command.
    """
    stopped = _drain_and_stop_local_server(force=force)
    interrupted = False
    try:
        yield
    except KeyboardInterrupt:
        interrupted = True
        raise
    finally:
        if interrupted:
            if stopped.server or stopped.daemon:
                click.echo(f"Upgrade interrupted. {_restart_hint(stopped)}", err=True)
        elif restart:
            try:
                _restart_local_processes_after_upgrade(stopped)
            except KeyboardInterrupt:
                click.echo(f"Restart interrupted. {_restart_hint(stopped)}", err=True)
                raise
        elif stopped.server or stopped.daemon:
            click.echo(
                f"Left {_restarted_processes_label(stopped)} stopped (--no-restart). "
                f"{_restart_hint(stopped)}"
            )


def _upgrade_vcs_install(
    info: _InstalledWheelInfo,
    *,
    check_only: bool,
    force: bool,
    restart: bool,
    pre: bool,
    extra_overrides: tuple[str, ...],
) -> None:
    """Update a git/VCS ``omni`` install by re-pulling its tracked ref.

    A git install's version string is frozen at whatever its source branch
    declares (e.g. ``0.1.0`` on an unbumped ``main``), so it cannot be
    compared against PyPI — that comparison reports a build *ahead* of the
    latest release as "behind" and never converges, because reinstalling the
    ref can't change the version string. Instead, compare the installed commit
    against the remote ref's HEAD, and after re-pulling verify the commit
    actually moved rather than asserting a PyPI version the ref can't produce.

    :param info: Installed-distribution metadata, with ``info.vcs_url`` set.
    :param check_only: Report status only; exit non-zero only when we can
        positively confirm the install is behind its tracked ref.
    :param force: Stop in-flight sessions immediately instead of draining.
    :param restart: Bring the stopped server / host daemon back after the re-pull.
    :param pre: Pass the installer's allow-pre-releases flag (no-op for git).
    :param extra_overrides: Extras supplied by ``omni upgrade --extra``.
    """
    from omnigent.update_check import (
        _build_upgrade_suggestion,
        _probe_installed_distribution,
        _remote_git_head,
        _run_upgrade_command,
        _upgrade_failure_message,
    )

    current_sha = info.commit_sha or ""
    cur_short = current_sha[:9] if current_sha else "unknown"
    remote_sha = _remote_git_head(info.vcs_url) if info.vcs_url else None
    remote_short = remote_sha[:9] if remote_sha else ""
    known_behind = bool(remote_sha and current_sha and remote_sha != current_sha)

    if remote_sha and current_sha and remote_sha == current_sha:
        click.echo(f"omnigent is up to date (git {cur_short}, tracking {info.vcs_url}).")
        return
    if known_behind:
        click.echo(
            f"A newer commit is available: {cur_short} → {remote_short} "
            f"(git install tracking {info.vcs_url})."
        )
    else:
        click.echo(
            f"This is a git install ({info.vcs_url} @ {cur_short}). The latest "
            "commit couldn't be determined; re-pulling the tracked ref."
        )

    if check_only:
        # Exit non-zero only when we KNOW it's behind, so `--check` stays a
        # reliable CI gate; an indeterminate remote is not a failure. SystemExit
        # (not ctx.exit) for the same reason as the PyPI path — main() runs the
        # group with standalone_mode=False, where ctx.exit's code is dropped.
        if known_behind:
            raise SystemExit(1)
        return

    if pre:
        # ``--pre`` only steers a PyPI resolve; a git install gets exactly the
        # commit its ref points at, so say so rather than implying it had effect.
        click.echo(
            "Note: --pre has no effect on a git install; the tracked ref decides the commit."
        )

    suggestion = _build_upgrade_suggestion(
        info,
        allow_prerelease=pre,
        extra_overrides=extra_overrides,
    )
    if not suggestion.runnable:
        raise click.ClickException(
            f"No automatic upgrade command is known for this install. {suggestion.command}."
        )

    with _local_server_stopped_for_upgrade(force=force, restart=restart):
        console = Console()
        code = _run_upgrade_command(suggestion.command, console)
        if code != 0:
            raise click.ClickException(
                _upgrade_failure_message(code, set(info.extras) | set(extra_overrides))
            )

        # Verify by commit, not exit code: a re-pull of a ref that hasn't moved (or
        # a pinned ref, or a cached reinstall) exits 0 without changing anything.
        _, new_sha = _probe_installed_distribution()
        if new_sha and current_sha and new_sha != current_sha:
            click.echo(f"✓ Updated to git {new_sha[:9]}.")
            return
        if known_behind and new_sha and new_sha == current_sha:
            # We positively confirmed the ref had advanced, yet the re-pull left the
            # install on the same commit — a silent no-op that would otherwise
            # recreate the "still behind" loop. Fail loudly, mirroring the PyPI guard.
            raise click.ClickException(
                f"The re-pull ran but the install is still at {cur_short} (the ref is at "
                f"{remote_short}). The ref may be pinned or the reinstall reused a cached "
                f"commit; try `uv tool install --reinstall {info.vcs_url}`."
            )
        if new_sha and current_sha and new_sha == current_sha:
            # Remote was indeterminate, so we never claimed it was behind — a
            # no-change re-pull is fine here.
            click.echo(
                f"Already on the latest commit of the tracked ref ({cur_short}); nothing changed."
            )
            return
        # Couldn't read the new commit — the re-pull ran, but don't assert a
        # result we can't confirm.
        click.echo(
            "Re-pulled the git ref. "
            f"Run `{cli_invocation(name='omni')} upgrade --check` to confirm."
        )


def _upgrade_to_nightly(
    info: _InstalledWheelInfo,
    *,
    check_only: bool,
    force: bool,
    restart: bool,
    extra_overrides: tuple[str, ...],
    dry_run: bool,
) -> None:
    """Move this install onto the newest nightly build (``--nightly``).

    Nightlies are ``vX.Y.Z.devYYYYMMDD`` git tags cut from the newest green
    commit on main; they never reach the package index. So "is there
    something newer" is answered by the repo's tags, and the upgrade is a
    git-pinned reinstall regardless of how omnigent was first installed:
    a registry install hops onto the channel, an older nightly moves
    forward, and a same-version rerun no-ops. The registry shapes that
    cannot record extras (pip / ``uv pip``) are refused with a manual
    command, mirroring the index upgrade path.

    :param info: Installed-distribution metadata.
    :param check_only: Only report; exit non-zero when running without
        ``--check`` would change the install.
    :param force: Stop in-flight sessions immediately instead of draining.
    :param restart: Bring the stopped server / host daemon back after the install.
    :param extra_overrides: Extras supplied by ``omni upgrade --extra``.
    :param dry_run: Print the command and exit without running it.
    """
    import importlib.metadata

    from packaging.version import InvalidVersion, Version

    from omnigent.update_check import (
        _NIGHTLY_REPO_URL,
        _build_nightly_upgrade_suggestion,
        _latest_nightly_version,
        _pip_hint_invocation,
        _probe_installed_distribution,
        _run_upgrade_command,
        _upgrade_failure_message,
        _uv_tool_receipt_path,
    )

    current = importlib.metadata.version("omnigent")
    target = _latest_nightly_version()
    if target is None:
        raise click.ClickException(
            "Couldn't find a nightly tag. Check your connection to github.com "
            "(nightlies are git tags, not index releases); if the nightly lane "
            "only just landed, the first tag appears after the next 04:30 UTC cut."
        )

    try:
        up_to_date = Version(current) == Version(target)
    except InvalidVersion:
        up_to_date = current == target
    if up_to_date:
        click.echo(f"omnigent is already on the newest nightly (v{current}).")
        return

    click.echo(f"Newest nightly: v{target} (currently v{current}).")
    if check_only:
        # Non-zero means "running --nightly would change the install", the
        # same contract as the release path's --check. SystemExit rather than
        # ctx.exit for the standalone_mode=False reason documented there.
        raise SystemExit(1)

    # Same safety rule as the index path: pip / `uv pip` do not record which
    # extras were requested, so a nightly hop cannot preserve them. Only
    # registry shapes are refused; a VCS install's recorded URL is already
    # the source of truth (matching _build_upgrade_suggestion's split).
    if info.vcs_url is None:
        manual = f"git+{_NIGHTLY_REPO_URL}@v{target}"
        if info.detected_installer == "pip":
            pip = _pip_hint_invocation()
            click.echo(
                "omnigent was installed with pip, and pip does not record which "
                f"extras were requested. `{cli_invocation(name='omni')} upgrade --nightly` "
                "cannot preserve them safely, so install the nightly manually:\n\n"
                f"    {pip} install --force-reinstall '{manual}'\n"
                "    # or, if you need extras:\n"
                f"    {pip} install --force-reinstall '{manual}#egg=omnigent[your,extras,here]'"
            )
            raise SystemExit(0)
        if info.detected_installer == "uv" and _uv_tool_receipt_path() is None:
            click.echo(
                "omnigent was installed with `uv pip`, not `uv tool install`. "
                "`uv pip` does not record which extras were requested, so "
                f"`{cli_invocation(name='omni')} upgrade --nightly` cannot preserve them "
                "safely. Install the nightly manually:\n\n"
                f"    uv pip install --force-reinstall '{manual}'\n"
                "    # or, if you need extras:\n"
                f"    uv pip install --force-reinstall '{manual}#egg=omnigent[your,extras,here]'"
            )
            raise SystemExit(0)

    suggestion = _build_nightly_upgrade_suggestion(info, target, extra_overrides=extra_overrides)
    if not suggestion.runnable:
        raise click.ClickException(
            f"No automatic upgrade command is known for this install. {suggestion.command}."
        )

    if dry_run:
        extras = sorted(set(extra_overrides or info.extras))
        click.echo(
            f"Detected installer: {info.detected_installer or info.installer}\n"
            f"Detected extras: {', '.join(extras) if extras else '(none)'}\n"
            f"Would run: {suggestion.command}"
        )
        return

    with _local_server_stopped_for_upgrade(force=force, restart=restart):
        console = Console()
        code = _run_upgrade_command(suggestion.command, console)
        if code != 0:
            raise click.ClickException(
                _upgrade_failure_message(code, set(info.extras) | set(extra_overrides))
            )

        # Same trust-the-disk verification as the release path: re-read the
        # version in a fresh subprocess instead of believing the exit code.
        new_version, _ = _probe_installed_distribution()
        if new_version == target:
            click.echo(f"✓ Upgraded to nightly v{target}.")
            return
        if new_version is None:
            click.echo(
                "Ran the upgrade command, but couldn't confirm the installed version. "
                f"Run `{cli_invocation(name='omni')} upgrade --nightly --check` to verify."
            )
            return
        raise click.ClickException(
            f"The upgrade command ran but omnigent is still v{new_version} (expected "
            f"v{target}). Try the command directly: {suggestion.command}"
        )


@cli.command("upgrade")
@click.option(
    "--check",
    "check_only",
    is_flag=True,
    help="Report whether a newer release is available, without upgrading. "
    "Exits non-zero when a newer release exists.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Stop in-flight sessions immediately instead of waiting for them to drain.",
)
@click.option(
    "--restart/--no-restart",
    "restart",
    default=True,
    show_default=True,
    help="Bring the background server and host daemon the upgrade stopped back up "
    "on the new version once the installer has run. --no-restart leaves them "
    "stopped until the next `omnigent start`.",
)
@click.option(
    "--pre",
    "pre",
    is_flag=True,
    help="Consider pre-releases (e.g. release candidates), and pass the "
    "installer's allow-pre-releases flag. Useful for validating a TestPyPI rc.",
)
@click.option(
    "--nightly",
    is_flag=True,
    help="Upgrade to the newest nightly build: a vX.Y.Z.devYYYYMMDD git tag "
    "installed straight from GitHub with your installer (needs git, plus "
    "Node 22 and pnpm to build the web UI). Skips the package index.",
)
@click.option(
    "--extra",
    "extra_overrides",
    multiple=True,
    help="Extra dependency set(s) to keep or add during the upgrade. "
    "May be given multiple times. Overrides extras detected from installer metadata.",
)
@click.option(
    "--target-version",
    help="Upgrade to a specific version instead of the latest release.",
)
@click.option(
    "--dry-run",
    is_flag=True,
    help="Print the detected install shape and upgrade command, then exit "
    "without stopping sessions or running the installer.",
)
def upgrade(
    check_only: bool,
    force: bool,
    restart: bool,
    pre: bool,
    nightly: bool,
    extra_overrides: tuple[str, ...],
    target_version: str | None,
    dry_run: bool,
) -> None:
    """Upgrade Omnigent to the latest release.

    Detects how omnigent was installed (uv tool / pipx), checks the
    configured index for a newer release and — unless ``--check`` — drains
    and stops the local background server and host daemon, runs the
    matching upgrade command, then restarts what it stopped on the new
    code. ``--no-restart`` leaves them down; the next ``omni`` invocation
    still spawns a fresh server (but not the host daemon) on the new version.

    In-flight agent sessions are waited on by default; pass ``--force`` to
    stop them immediately. Pass ``--pre`` to consider pre-releases (rc /
    beta). Pass ``--extra`` to keep or add extras that the installer did not
    record. Use ``--target-version`` when validating a specific release.
    Pass ``--nightly`` to move onto the newest nightly build instead:
    nightlies are git tags that never reach the index, so that path
    reinstalls from GitHub pinned to the newest nightly tag (``--extra``,
    ``--dry-run``, and ``--check`` compose with it; ``--pre`` and
    ``--target-version`` do not apply).

    Requires the install to have come from a tool that records extras:
    ``uv tool install`` or ``pipx install``. ``pip`` does not record
    extras, so ``omni upgrade`` refuses to auto-upgrade it and prints the
    manual command instead, as it does for Homebrew installs. Source
    checkouts / editable installs are not upgraded here — update those with
    ``git pull``.

    :param check_only: Only report availability; do not upgrade. Exits
        with status 1 when a newer release exists.
    :param force: Stop in-flight sessions immediately rather than draining.
    :param restart: Relaunch the stopped server / host daemon after the
        installer runs.
    :param pre: Consider pre-releases and allow the installer to fetch them.
    :param nightly: Upgrade to the newest nightly git tag instead of the
        latest index release.
    :param extra_overrides: Extras requested via ``--extra``.
    :param target_version: Pin the upgrade to this version.
    :param dry_run: Print the command and exit without running it.
    :returns: None.
    """
    import importlib.metadata

    from omnigent.update_check import (
        _UPGRADE_INDEX_TIMEOUT_SECONDS,
        _build_upgrade_suggestion,
        _find_repo_root,
        _is_newer,
        _pip_hint_invocation,
        _probe_installed_distribution,
        _read_installed_wheel_info,
        _run_upgrade_command,
        _upgrade_failure_message,
        _uv_tool_receipt_path,
        fetch_latest_version,
    )

    if nightly and target_version:
        raise click.UsageError(
            "--nightly and --target-version are mutually exclusive: --nightly "
            "always tracks the newest nightly tag. To install a specific "
            "nightly, run your installer against that tag directly, e.g. "
            "`uv tool install --force git+https://github.com/omnigent-ai/omnigent@v0.8.0.dev20260801`."
        )

    # Source checkout / editable install — there's no released wheel to
    # swap in place; the correct update path is git, not a reinstall.
    if _find_repo_root() is not None:
        raise click.ClickException(
            "This is a source checkout — update it with `git pull` (and reinstall "
            f"dependencies), not `{cli_invocation(name='omni')} upgrade`."
        )
    info = _read_installed_wheel_info()
    if info is None:
        raise click.ClickException(
            "Couldn't determine how omnigent is installed; upgrade it manually."
        )
    if info.is_editable:
        raise click.ClickException(
            "This is an editable install — update it with `git pull`, "
            f"not `{cli_invocation(name='omni')} upgrade`."
        )

    # Homebrew owns its keg and deletes the old one (with the interpreter
    # running this command) on upgrade, so every upgrade must go through brew.
    # Its post-install cleaner rewrites the keg's INSTALLER to "brew".
    if info.detected_installer == "brew" and not check_only:
        click.echo(
            "omnigent was installed with Homebrew, which manages its files. "
            "Upgrade it with Homebrew instead:\n\n"
            "    brew upgrade omnigent-ai/tap/omnigent\n"
            "    # or, for a --HEAD install:\n"
            "    brew upgrade --fetch-HEAD omnigent-ai/tap/omnigent\n\n"
            "The tap's formula is updated after each PyPI release, so it can "
            "briefly lag the newest version."
        )
        raise SystemExit(0)

    # Nightly channel: resolved from git tags, not the index, and applies to
    # every install shape, so it dispatches before the VCS-vs-registry split
    # (a VCS install pinned to an older nightly tag must move tags, not
    # re-pull its pinned ref).
    if nightly:
        _upgrade_to_nightly(
            info,
            check_only=check_only,
            force=force,
            restart=restart,
            extra_overrides=extra_overrides,
            dry_run=dry_run,
        )
        return

    # A git/VCS install tracks a moving git ref, not a PyPI release. Its
    # version string (a frozen ``0.1.0`` on an unbumped ``main``, say) is NOT
    # comparable to the latest PyPI release: comparing them reports a build
    # that is *ahead* of the release as "behind" and loops forever, because
    # reinstalling the ref can never change that version string. For these
    # installs "upgrade" means re-pulling the ref — compared and verified by
    # commit, not by PyPI version.
    if info.vcs_url:
        _upgrade_vcs_install(
            info,
            check_only=check_only,
            force=force,
            restart=restart,
            pre=pre,
            extra_overrides=extra_overrides,
        )
        return

    # pip / ``uv pip`` do not record which extras were requested for a plain
    # registry install. Auto-upgrade cannot preserve them safely, so we print
    # a manual command instead. We still allow ``--check`` because that only
    # reports availability.
    if not check_only:
        if info.detected_installer == "pip":
            pip = _pip_hint_invocation()
            click.echo(
                "omnigent was installed with pip, and pip does not record which extras "
                f"were requested. `{cli_invocation(name='omni')} upgrade` cannot preserve them "
                "safely, so you should upgrade manually:\n\n"
                f"    {pip} install -U omnigent\n"
                "    # or, if you need extras:\n"
                f"    {pip} install -U 'omnigent[your,extras,here]'"
            )
            raise SystemExit(0)
        if info.detected_installer == "uv" and _uv_tool_receipt_path() is None:
            click.echo(
                "omnigent was installed with `uv pip`, not `uv tool install`. "
                "`uv pip` does not record which extras were requested, so "
                f"`{cli_invocation(name='omni')} upgrade` cannot preserve them safely. "
                "Upgrade manually:\n\n"
                "    uv pip install -U omnigent\n"
                "    # or, if you need extras:\n"
                "    uv pip install -U 'omnigent[your,extras,here]'"
            )
            raise SystemExit(0)

    current = importlib.metadata.version("omnigent")
    latest: str | None
    if target_version:
        # A pinned target version means we don't have to ask the index what
        # "latest" is. Treat the target as the desired release. This is
        # especially useful for release validation against a specific rc or
        # testing the upgrade path when the current dev version is already
        # newer than anything on PyPI.
        latest = target_version
        click.echo(f"Targeting v{latest}.")
    else:
        # User-initiated: a more forgiving timeout + one retry so a momentarily slow
        # mirror doesn't spuriously report the index as unreachable.
        latest = fetch_latest_version(
            include_prereleases=pre, timeout=_UPGRADE_INDEX_TIMEOUT_SECONDS, attempts=2
        )
        if latest is None:
            raise click.ClickException(
                "Couldn't reach the package index to check for a newer release. Check your "
                "connection (or OMNIGENT_INDEX_URL / your configured index) and try again."
            )
        if not _is_newer(latest, current):
            click.echo(f"omnigent is up to date (v{current}).")
            return

        click.echo(f"A new release is available: v{current} → v{latest}.")

    if check_only:
        # Non-zero so scripts/CI can gate on "an upgrade is available".
        # SystemExit (not ctx.exit) because main() runs the group with
        # standalone_mode=False, where ctx.exit's code is returned and
        # dropped rather than applied — SystemExit propagates correctly.
        raise SystemExit(1)

    suggestion = _build_upgrade_suggestion(
        info,
        allow_prerelease=pre,
        extra_overrides=extra_overrides,
        target_version=target_version,
    )
    if not suggestion.runnable:
        raise click.ClickException(
            f"No automatic upgrade command is known for this install. {suggestion.command}."
        )

    if dry_run:
        extras = sorted(set(extra_overrides or info.extras))
        click.echo(
            f"Detected installer: {info.detected_installer or info.installer}\n"
            f"Detected extras: {', '.join(extras) if extras else '(none)'}\n"
            f"Would run: {suggestion.command}"
        )
        return

    with _local_server_stopped_for_upgrade(force=force, restart=restart):
        console = Console()
        code = _run_upgrade_command(suggestion.command, console)
        if code != 0:
            raise click.ClickException(
                _upgrade_failure_message(code, set(info.extras) | set(extra_overrides))
            )

        # Trust the installed version, not the exit code: re-read it in a fresh
        # subprocess, since a no-op upgrade (pinned spec, cooldown/exclude-newer,
        # stale index cache) exits 0 without moving.
        new_version, _ = _probe_installed_distribution()
        if new_version is None:
            click.echo(
                "Ran the upgrade command, but couldn't confirm the installed version. "
                f"Run `{cli_invocation(name='omni')} upgrade --check` to verify."
            )
            return
        expected_version = target_version or latest
        if _is_newer(new_version, current):
            click.echo(f"✓ Upgraded to v{new_version}.")
            return
        raise click.ClickException(
            f"The upgrade command ran but omnigent is still v{new_version} (expected "
            f"v{expected_version}). The install is likely version-pinned, a cooldown / "
            "exclude-newer is excluding the new release, or the index cache is stale. "
            "Reinstall it explicitly — e.g. `uv tool upgrade --reinstall omnigent` or "
            f"`pip install --force-reinstall 'omnigent=={expected_version}'`."
        )


# ``omni update`` is an alias for ``omni upgrade`` — mistyping the latter as
# the former is common, and silently doing nothing is annoying. Registering
# the same Command object under a second name shares the exact callback,
# options, and semantics; there is no duplicated implementation to drift.
cli.add_command(upgrade, name="update")


def _bundle(source: Path) -> bytes:
    """
    Produce a tar.gz bundle from a directory or standalone
    Omnigent YAML file, or pass through an existing tarball.

    Environment variable references (``${VAR}``) in
    ``config.yaml`` and ``tools/mcp/*.yaml`` are expanded
    using the client's environment before bundling. This
    ensures the server receives resolved secrets rather
    than unresolved ``${VAR}`` references it cannot
    resolve.

    :param source: Path to an agent image directory,
        standalone Omnigent YAML file, or an existing
        ``.tar.gz`` bundle file.
    :returns: The gzipped tarball bytes.
    :raises OmnigentError: If a required env var is
        missing during expansion.
    """
    import io
    import tarfile

    if source.is_file() and source.suffix.lower() in {".yaml", ".yml"}:
        from omnigent.spec import materialize_bundle

        with tempfile.TemporaryDirectory() as tmpdir:
            bundle_dir = materialize_bundle(source, Path(tmpdir) / "bundle")
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                for file_path in bundle_dir.rglob("*"):
                    if file_path.is_file():
                        tf.add(str(file_path), arcname=str(file_path.relative_to(bundle_dir)))
            return buf.getvalue()

    if source.is_file():
        return source.read_bytes()

    # Pre-resolve env vars in YAML files that contain secrets.
    resolved = _resolve_bundle_env_vars(source)

    buf = io.BytesIO()
    # dereference: linked paths can share an inode, and the server refuses hardlink members.
    with tarfile.open(fileobj=buf, mode="w:gz", dereference=True) as tf:
        for file_path, arcname in _bundle_files(source):
            if arcname in resolved:
                # Write the resolved YAML instead of the
                # original file (which has ${VAR} refs).
                data = resolved[arcname].encode("utf-8")
                info = tarfile.TarInfo(name=arcname)
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            else:
                tf.add(str(file_path), arcname=arcname)
    return buf.getvalue()


def _bundle_files(source: Path) -> Iterator[tuple[Path, str]]:
    """
    Yield ``(real_path, arcname)`` for every file in an agent directory.

    Symlinks are followed and bundled as regular files, since the server
    refuses links, so shared skills can be linked into ``skills/``. A link must
    resolve inside the enclosing Git checkout (or *source* outside one); dangling,
    escaping and looping links fail instead of silently dropping content, as do
    links into the repository's ``.git`` directory and unreadable directories.
    Entries that are not regular files (FIFOs, sockets, devices) are skipped as before.

    :param source: The agent image directory.
    :raises OmnigentError: If a symlink is dangling, loops, or resolves outside
        the allowed root.
    """
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.runtime.filesystem_registry import detect_git_root

    def resolve(path: Path) -> Path:
        rel = path.relative_to(source)
        try:
            return path.resolve(strict=True)
        except (OSError, RuntimeError) as exc:
            # Python 3.12 reports loops as RuntimeError; 3.13+ as OSError(ELOOP).
            if isinstance(exc, RuntimeError) or exc.errno == errno.ELOOP:
                reason = "is a symlink loop"
            elif exc.errno in (errno.ENOENT, errno.ENOTDIR):
                reason = "is a dangling symlink"
            else:
                reason = f"cannot be resolved ({exc.strerror})"
            raise OmnigentError(
                f"{rel} {reason}; cannot bundle it.", code=ErrorCode.INVALID_INPUT
            ) from exc

    def unreadable(exc: OSError) -> None:
        raise OmnigentError(
            f"{exc.filename} cannot be read ({exc.strerror}); cannot bundle it.",
            code=ErrorCode.INVALID_INPUT,
        ) from exc

    root = source.resolve()
    boundary = detect_git_root(root) or root
    # Links must not pull in repository metadata such as remote URLs with credentials.
    git_dir = boundary / ".git"
    # Real directories on the walk's path to each visited directory, itself included.
    lineage: dict[str, tuple[Path, ...]] = {}
    for dirpath, dirnames, filenames in os.walk(source, followlinks=True, onerror=unreadable):
        current = Path(dirpath)
        real_dir = resolve(current)
        ancestors = lineage.get(os.path.dirname(dirpath), ()) if current != source else ()
        if real_dir in ancestors:
            raise OmnigentError(
                f"{current.relative_to(source)} is a symlink loop; cannot bundle it.",
                code=ErrorCode.INVALID_INPUT,
            )
        lineage[dirpath] = (*ancestors, real_dir)
        dirnames.sort()
        files = set(filenames)
        for name in [*dirnames, *sorted(files)]:
            path = current / name
            real = resolve(path)
            rel = path.relative_to(source)
            if real != root / rel and not real.is_relative_to(boundary):
                raise OmnigentError(
                    f"{rel} resolves to {real}, outside {boundary}; "
                    "only symlinks within the agent's checkout can be bundled.",
                    code=ErrorCode.INVALID_INPUT,
                )
            if real != root / rel and real.is_relative_to(git_dir):
                raise OmnigentError(
                    f"{rel} resolves into the repository's .git directory; cannot bundle it.",
                    code=ErrorCode.INVALID_INPUT,
                )
            if name in files and real.is_file():
                yield real, str(rel)


def _resolve_bundle_env_vars(source: Path) -> dict[str, str]:
    """
    Expand ``${VAR}`` references in YAML files that contain
    secrets, using the client's environment.

    Returns a mapping of ``arcname → resolved YAML text`` for
    files that were modified. Files without env var references
    are omitted (bundled as-is).

    Expanded fields:

    - ``config.yaml``: ``llm.connection.*`` and
      ``executor.connection.*`` values, ``executor.auth``
      ``api_key`` / ``base_url`` (when ``type: api_key``),
      ``tools.builtins[*]`` dict-entry values (except ``name``), and
      inline ``tools.<name>`` MCP servers' ``url``, ``headers.*`` and
      ``env.*`` values
    - ``tools/mcp/*.yaml``: ``url``, ``headers.*`` and ``env.*`` values

    These mirror the server-side parser's ``${VAR}`` expansion
    sites. Resolving here, against the client's own environment,
    is what keeps secrets working now that the server refuses to
    expand tenant-uploaded bundles against its process env.

    :param source: The agent image directory.
    :returns: ``{arcname: resolved_yaml_text}`` for files
        that had env vars expanded.
    :raises OmnigentError: If a ``${VAR}`` reference
        cannot be resolved from the environment.
    """
    from omnigent.spec import expand_env_vars

    resolved: dict[str, str] = {}

    # ── config.yaml ──────────────────────────────────
    config_path = source / "config.yaml"
    if config_path.exists():
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict):
            changed = _expand_config_env_vars(raw, expand_env_vars)
            if changed:
                resolved["config.yaml"] = yaml.dump(
                    raw,
                    default_flow_style=False,
                )

    # ── tools/mcp/*.yaml ─────────────────────────────
    mcp_dir = source / "tools" / "mcp"
    if mcp_dir.is_dir():
        for yaml_file in sorted(mcp_dir.glob("*.yaml")):
            raw = yaml.safe_load(yaml_file.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                continue
            if _expand_mcp_server_env_vars(raw, expand_env_vars):
                arcname = str(yaml_file.relative_to(source))
                resolved[arcname] = yaml.dump(
                    raw,
                    default_flow_style=False,
                )

    return resolved


class _LLMDeploy(BaseModel):  # type: ignore[explicit-any]  # Pydantic extra="allow" stubs use Any
    """
    Pydantic model for the ``llm:`` block during deploy-time
    env var expansion.

    :param connection: Key-value pairs for LLM connection
        config, e.g. ``{"api_key": "${OPENAI_API_KEY}"}``.
    """

    model_config = ConfigDict(extra="allow")
    connection: dict[str, str] | None = None


class _BuiltinEntry(BaseModel):  # type: ignore[explicit-any]  # Pydantic extra="allow" stubs use Any
    """
    Pydantic model for a single dict entry in
    ``tools.builtins`` during deploy-time env var expansion.

    :param name: The built-in tool name, e.g.
        ``"web_search"``.
    """

    model_config = ConfigDict(extra="allow")
    name: str


class _ToolsDeploy(BaseModel):  # type: ignore[explicit-any]  # builtins field is list[str | dict[str, Any]]
    """
    Pydantic model for the ``tools:`` block during deploy-time
    env var expansion.

    :param builtins: Mixed list of string tool names and dict
        entries with config fields, e.g.
        ``["web_search", {"name": "web_search",
        "api_key": "${KEY}"}]``.
    """

    model_config = ConfigDict(extra="allow")
    builtins: list[str | dict[str, Any]] | None = None  # type: ignore[explicit-any]


class _ExecutorDeploy(BaseModel):  # type: ignore[explicit-any]  # auth is a free-form mapping
    """
    Pydantic model for the ``executor:`` block during deploy-time
    env var expansion.

    Mirrors the secret-bearing fields the server-side parser
    expands (``omnigent/spec/parser.py`` — ``_parse_executor`` /
    ``_parse_executor_auth``): the ``connection`` dict and, for
    ``auth.type == "api_key"``, the ``api_key`` / ``base_url``
    values. Resolving these client-side keeps ``${VAR}`` working
    for operator specs now that the server no longer expands
    tenant bundles.

    :param connection: Key-value pairs for executor connection
        config, e.g. ``{"api_key": "${OPENAI_API_KEY}"}``.
    :param auth: The ``auth:`` mapping, e.g.
        ``{"type": "api_key", "api_key": "${OPENAI_API_KEY}"}``.
        Only expanded when ``type == "api_key"``.
    """

    model_config = ConfigDict(extra="allow")
    connection: dict[str, str] | None = None
    auth: dict[str, Any] | None = None  # type: ignore[explicit-any]


class _DeployConfig(BaseModel):  # type: ignore[explicit-any]  # Pydantic extra="allow" stubs use Any
    """
    Pydantic model for the top-level config.yaml structure
    during deploy-time env var expansion.

    Only the fields containing secrets (``llm``, ``executor``,
    ``tools``) are modeled; all other fields pass through via
    ``extra="allow"``.

    :param llm: The LLM configuration block, or ``None``
        if absent.
    :param executor: The executor configuration block, or
        ``None`` if absent.
    :param tools: The tools configuration block, or ``None``
        if absent.
    """

    model_config = ConfigDict(extra="allow")
    llm: _LLMDeploy | None = None
    executor: _ExecutorDeploy | None = None
    tools: _ToolsDeploy | None = None


def _expand_config_env_vars(  # type: ignore[explicit-any]  # raw is parsed YAML (heterogeneous values)
    raw: dict[str, Any],
    expand_fn: Callable[[dict[str, str]], dict[str, str]],
) -> bool:
    """
    Expand ``${VAR}`` references in-place in a parsed
    ``config.yaml`` dict. Returns ``True`` if any field
    was expanded.

    Expanded fields (mirrors the server-side parser's expansion
    sites so operator specs resolve identically client-side now
    that the server no longer expands tenant bundles):

    - ``llm.connection`` — all values
    - ``executor.connection`` — all values
    - ``executor.auth`` — ``api_key`` / ``base_url`` when
      ``type == "api_key"``
    - ``tools.builtins[*]`` — dict-entry values except ``name``
    - ``tools.<name>`` inline MCP servers — ``url``, ``headers`` and
      ``env`` values

    :param raw: The parsed config.yaml dict (modified in-place).
    :param expand_fn: Callable that expands env var references
        in a string-to-string dict, e.g.
        :func:`omnigent.spec.expand_env_vars`.
    :returns: ``True`` if any values were expanded.
    """
    cfg = _DeployConfig.model_validate(raw)
    changed = False

    if cfg.llm is not None and cfg.llm.connection is not None:
        raw["llm"]["connection"] = expand_fn(cfg.llm.connection)
        changed = True

    if cfg.executor is not None and cfg.executor.connection is not None:
        raw["executor"]["connection"] = expand_fn(cfg.executor.connection)
        changed = True

    # ``executor.auth`` with ``type: api_key`` — only ``api_key`` and
    # ``base_url`` are secret-bearing (matches _parse_executor_auth).
    if (
        cfg.executor is not None
        and cfg.executor.auth is not None
        and cfg.executor.auth.get("type") == "api_key"
    ):
        from omnigent.errors import ErrorCode, OmnigentError
        from omnigent.spec.parser import _api_key_source_env_names

        raw_key = cfg.executor.auth.get("api_key")
        if isinstance(raw_key, str):
            source_names = _api_key_source_env_names(raw_key)
            if source_names:
                auth = raw["executor"]["auth"]
                existing_names = auth.get("source_env_names", [])
                if not isinstance(existing_names, list) or any(
                    not isinstance(name, str) for name in existing_names
                ):
                    raise OmnigentError(
                        "executor.auth.source_env_names must be a list of "
                        "environment variable names",
                        code=ErrorCode.INVALID_INPUT,
                    )
                auth["source_env_names"] = sorted(set(existing_names).union(source_names))
        auth_secrets = {
            k: str(cfg.executor.auth[k])
            for k in ("api_key", "base_url")
            if cfg.executor.auth.get(k) is not None
        }
        if auth_secrets:
            raw["executor"]["auth"].update(expand_fn(auth_secrets))
            changed = True

    if cfg.tools is not None and cfg.tools.builtins is not None:
        changed = (
            _expand_builtin_env_vars(
                raw["tools"]["builtins"],
                cfg.tools.builtins,
                expand_fn,
            )
            or changed
        )

    return _expand_inline_mcp_env_vars(raw.get("tools"), expand_fn) or changed


def _expand_inline_mcp_env_vars(
    raw_tools: object,
    expand_fn: Callable[[dict[str, str]], dict[str, str]],
) -> bool:
    """
    Expand ``${VAR}`` references in inline ``type: mcp`` entries of
    config.yaml's ``tools:`` block, modifying them in-place.

    Selects the same entries the parser's ``_parse_inline_mcp_servers``
    expands: mappings with ``type: mcp`` under a non-reserved key that
    declare a ``command`` or ``url``.

    :param raw_tools: The raw ``tools:`` value from config.yaml, e.g.
        ``{"search": {"type": "mcp", "url": "${SEARCH_URL}"}}``.
        Non-dict values are ignored.
    :param expand_fn: Callable that expands env var references
        in a string-to-string dict.
    :returns: ``True`` if any values were expanded.
    """
    from omnigent.spec.parser import _TOOLS_CONFIG_KEYS

    if not isinstance(raw_tools, dict):
        return False
    changed = False
    for key, entry in raw_tools.items():
        if key in _TOOLS_CONFIG_KEYS or not isinstance(entry, dict):
            continue
        if str(entry.get("type", "")) != "mcp":
            continue
        if entry.get("command") is None and entry.get("url") is None:
            continue
        changed = _expand_mcp_server_env_vars(entry, expand_fn) or changed
    return changed


def _expand_mcp_server_env_vars(  # type: ignore[explicit-any]  # raw is parsed YAML
    raw: dict[str, Any],
    expand_fn: Callable[[dict[str, str]], dict[str, str]],
) -> bool:
    """
    Expand ``${VAR}`` references in one MCP server declaration's
    ``url``, ``headers`` and ``env``, modifying *raw* in-place.

    These are the fields the parser expands for MCP servers. The
    server re-parses uploaded bundles without expansion, so they are
    resolved here from the uploading user's environment instead.

    :param raw: One MCP server mapping from ``tools/mcp/*.yaml`` or an
        inline ``tools.<name>`` entry, e.g.
        ``{"url": "${MCP_URL}", "headers": {"Authorization": "Bearer ${TOKEN}"}}``.
    :param expand_fn: Callable that expands env var references
        in a string-to-string dict.
    :returns: ``True`` if expansion changed any value; literal-only
        fields are left untouched so the file can ship unmodified.
    :raises OmnigentError: If a ``${VAR}`` reference cannot be
        resolved from the environment.
    """
    changed = False
    url = raw.get("url")
    if url is not None:
        expanded_url = expand_fn({"url": str(url)})["url"]
        if expanded_url != str(url):
            raw["url"] = expanded_url
            changed = True
    for field in ("headers", "env"):
        value = raw.get(field)
        if isinstance(value, dict):
            original = {str(k): str(v) for k, v in value.items()}
            expanded = expand_fn(original)
            if expanded != original:
                raw[field] = expanded
                changed = True
    return changed


def _expand_builtin_env_vars(  # type: ignore[explicit-any]  # entries are parsed YAML dicts
    raw_builtins: list[str | dict[str, Any]],
    parsed_builtins: list[str | dict[str, Any]],
    expand_fn: Callable[[dict[str, str]], dict[str, str]],
) -> bool:
    """
    Expand ``${VAR}`` references in dict entries of
    ``tools.builtins``, modifying *raw_builtins* in-place.

    String entries are skipped (no config to expand). Dict
    entries have all fields except ``name`` expanded.

    :param raw_builtins: The mutable builtins list from the
        raw config dict (modified in-place).
    :param parsed_builtins: The Pydantic-parsed builtins list
        used for typed access.
    :param expand_fn: Callable that expands env var references
        in a string-to-string dict.
    :returns: ``True`` if any values were expanded.
    """
    changed = False
    for i, entry in enumerate(parsed_builtins):
        if not isinstance(entry, dict):
            continue
        parsed = _BuiltinEntry.model_validate(entry)
        # Extra fields are the tool-specific config (api_key, etc.).
        config_fields = (
            {str(k): str(v) for k, v in parsed.model_extra.items()} if parsed.model_extra else {}
        )
        if config_fields:
            expanded = expand_fn(config_fields)
            raw_builtins[i] = {"name": parsed.name, **expanded}
            changed = True
    return changed


@cli.command(
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
    }
)
@click.argument("run_args", nargs=-1, type=click.UNPROCESSED)
def polly(run_args: tuple[str, ...]) -> None:
    # Param docs live in comments — Click uses the docstring for --help.
    # :param run_args: Pass-through args for ``run``.
    """Launch polly, the bundled multi-agent coding orchestrator.

    Shorthand for ``omnigent run`` on the packaged polly agent — the default
    agent ``omnigent run`` launches when a Claude credential is configured.
    All ``run`` options are accepted and forwarded.

    \b
    Examples:
      omnigent polly
      omnigent polly -p "review the last commit"
      omnigent polly --server https://<app>.databricksapps.com
    """
    _run_bundled_agent("polly", run_args)


@cli.command(
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
    }
)
@click.argument("run_args", nargs=-1, type=click.UNPROCESSED)
def debby(run_args: tuple[str, ...]) -> None:
    # Param docs live in comments — Click uses the docstring for --help.
    # :param run_args: Pass-through args for ``run``.
    """Launch debby, the bundled two-headed brainstorming agent.

    Shorthand for ``omnigent run`` on the packaged debby agent. Debby fans
    every question out to both a Claude and a GPT sub-agent, so a Claude
    and an OpenAI provider must both be configured. All ``run`` options are
    accepted and forwarded.

    \b
    Examples:
      omnigent debby
      omnigent debby -p "name ideas for a CLI that runs agents"
    """
    _run_bundled_agent("debby", run_args)


@cli.command(
    context_settings={
        "ignore_unknown_options": True,
        "allow_extra_args": True,
    }
)
@click.argument("run_args", nargs=-1, type=click.UNPROCESSED)
def copilot(run_args: tuple[str, ...]) -> None:
    """Launch GitHub Copilot with Omnigent.

    Shorthand for ``omnigent run --harness copilot``; every ``run`` option is forwarded."""
    _run_harness_shorthand("copilot", run_args)


@cli.command()
@click.argument("target", required=False, metavar="[CONV_ID]")
@click.option(
    "--server",
    default=None,
    help=(
        "Remote omnigent URL. When set, the picker / lookup queries "
        "this server instead of starting a local one. Required when "
        "running ``omnigent resume`` without a conversation id."
    ),
)
def resume(
    target: str | None,
    server: str | None,
) -> None:
    # Click uses the docstring as --help text — keep param docs in
    # comments so they don't leak into CLI output.
    #
    # :param target: Optional Omnigent conversation id, e.g.
    #     ``"conv_abc123"``. None falls through to the picker.
    # :param server: Remote Omnigent server URL (optional in id mode;
    #     required in picker mode).
    """Resume an Omnigent conversation, auto-dispatching by runtime.

    \b
    With CONV_ID: looks up the conversation and dispatches to the
    matching wrapper. claude-native sessions land in
    ``omnigent claude``; everything else surfaces a clear hint to
    use ``omnigent run --resume <id> <agent.yaml>``.

    \b
    Without CONV_ID: opens a cross-agent picker over your prior
    conversations (requires ``--server``). Dispatch follows from
    the row you select.

    \b
    Examples:
      omnigent resume conv_abc123
      omnigent resume conv_abc123 --server https://<app>.databricksapps.com
      omnigent resume --server https://<app>.databricksapps.com
    """
    from omnigent.resume_dispatch import run_resume

    run_resume(
        target=target,
        server=_resolve_server_url(server).api_base if server else server,
    )


_IMPORT_BATCH_MAX_WORKERS = 8
# Per-request timeout for one ``POST /v1/imports``. A deployment whose server
# streams longer saves can raise it.
_IMPORT_REQUEST_TIMEOUT_S = 120.0


@dataclass
class _SessionImportResult:
    """Outcome of importing one source session.

    Shared by the single-session path and the parallel batch path so both
    interpret the same statuses.
    """

    session_id: str
    status: Literal["imported", "already", "empty", "unreachable", "failed", "load_error"]
    item_count: int = 0
    link: str | None = None
    message: str | None = None
    raw_exc: BaseException | None = None
    # Stable import code from the server (``ImportErrorCode``), when it sent one.
    code: str | None = None
    retryable: bool = True
    # "label: command" lines that fix the failure, printed indented under it.
    fix_commands: tuple[str, ...] = ()
    # HTTP status of a failed import request, when the server answered.
    http_status: int | None = None
    # Latest items left out because the history was over the import cap.
    trimmed_item_count: int = 0
    # An uncounted amount of later history was left out (a read budget stopped early).
    later_history_omitted: bool = False
    # An uncounted amount of earlier history was left out (read from the transcript's end).
    earlier_history_omitted: bool = False
    # Only the history from the last compaction onward was sent, because the
    # whole session was rejected as too large.
    trimmed: bool = False


@dataclass(frozen=True)
class _ImportErrorBody:
    """What a failed ``POST /v1/imports`` response says, across server versions."""

    message: str
    import_code: str | None = None
    retryable: bool = True
    fix_commands: tuple[str, ...] = ()
    # The existing session a duplicate (409) import points at.
    session_id: str | None = None
    # Server log correlation id for an ``internal`` failure.
    error_id: str | None = None


def _fix_command_lines(value: object) -> tuple[str, ...]:
    """``fix_commands`` as printable lines.

    Newer servers send ``{"label", "command"}`` entries (printed
    ``label: command``); older ones plain strings (printed as-is).
    """
    if not isinstance(value, list):
        return ()
    lines: list[str] = []
    for entry in value:
        if isinstance(entry, str) and entry.strip():
            lines.append(entry)
        elif isinstance(entry, dict):
            command = entry.get("command")
            label = entry.get("label")
            if not isinstance(command, str) or not command.strip():
                continue
            lines.append(f"{label}: {command}" if isinstance(label, str) and label else command)
    return tuple(lines)


def _import_cli_error(message: str, *, host_related: bool = False) -> click.ClickException:
    """A ClickException for ``omnigent import`` that names only the real cause.

    The top-level stale-host hint (``omnigent stop``) is advice for runner
    tunnel rejections; an import failure (an oversized session, a storage
    error, a bad transcript) gets it only when the failure is the host's tunnel.
    """
    from omnigent.cli_diagnostics import SUPPRESS_RECOVERY_HINT_ATTR

    exc = click.ClickException(message)
    if not host_related:
        setattr(exc, SUPPRESS_RECOVERY_HINT_ATTR, True)
    return exc


def _is_host_related_import_failure(code: str | None) -> bool:
    """Whether a failed import is about the host tunnel.

    Only those failures can be helped by the stale-host ``omnigent stop`` hint. A 401
    is not one: the server refused the credential the CLI signed its own request with.
    """
    from omnigent.session_import.errors import ImportErrorCode

    host_tunnel_codes = (
        ImportErrorCode.HOST_OFFLINE,
        ImportErrorCode.HOST_UNREACHABLE,
        ImportErrorCode.HOST_DISCONNECTED,
        ImportErrorCode.HOST_UNRESPONSIVE,
    )
    return code in host_tunnel_codes


def _rejected_import_credential_hint(base_url: str) -> str:
    """What to check when the server refuses the CLI's own credential (HTTP 401).

    The override token, when set, takes precedence over a saved ``omnigent login``,
    so a token minted elsewhere can refuse a login that would otherwise succeed.
    """
    from omnigent.chat import _REMOTE_AUTH_TOKEN_ENV

    if os.environ.get(_REMOTE_AUTH_TOKEN_ENV, "").strip():
        return (
            f"The server rejected the token in {_REMOTE_AUTH_TOKEN_ENV}, which this CLI "
            "sends instead of your `omnigent login`. Check which profile or workspace "
            "minted it, then unset it or set a token for this server."
        )
    import urllib.parse

    from omnigent.util.server_url import display_server_url

    # The hint prints a copy-pasteable login command, so drop any URL userinfo.
    parsed = urllib.parse.urlsplit(base_url)
    display = display_server_url(parsed._replace(netloc=parsed.netloc.rpartition("@")[2]).geturl())
    return (
        "The server rejected the credential this CLI sent. Check which profile or "
        "workspace minted it: a Databricks CLI profile (DATABRICKS_CONFIG_PROFILE, "
        "DATABRICKS_HOST) for another workspace is not accepted here. "
        f"If your login expired or was revoked, run `{cli_invocation()} login {display}`."
    )


# Older servers name the existing session only in the 409 message.
_EXISTING_SESSION_RE = re.compile(r"already exists as (\S+?)\.?$")

# How servers without import codes word a duplicate. Their other 409s (an import
# that did not finish) are failures with their own message.
_LEGACY_DUPLICATE_RE = re.compile(r"already (?:been )?imported|already exists as ")

# Statuses for an import a server rejects as sent, so re-running the same
# command fails again; anything else (a 5xx, a gateway page) may be transient.
_IMPORT_REJECTED_STATUSES = frozenset({400, 401, 403, 404, 409, 413, 422})


def _parse_import_error(response: Any) -> _ImportErrorBody:  # type: ignore[explicit-any]
    """Extract a readable failure from an import error response.

    Newer servers send ``{"error": {"message", "import_code", "retryable",
    ...}}``; older ones only ``message`` (or FastAPI's ``detail``). Falls back
    to the raw body so nothing is ever reported blank.
    """
    from omnigent.session_import.errors import ImportErrorCode, import_code_is_retryable

    try:
        body = response.json()
    except ValueError:
        body = None
    # Without an import code (an older server), the status says whether a retry can help.
    transient = response.status_code not in _IMPORT_REJECTED_STATUSES
    error = body.get("error") if isinstance(body, dict) else None
    if isinstance(error, dict):
        message = error.get("message")
        import_code = error.get("import_code")
        code = import_code if isinstance(import_code, str) and import_code else None
        retryable = error.get("retryable")
        fixes = error.get("fix_commands")
        error_id = error.get("error_id")
        session_id = error.get("session_id")
        if not isinstance(session_id, str) and isinstance(message, str):
            match = _EXISTING_SESSION_RE.search(message)
            session_id = match.group(1) if match else None
        return _ImportErrorBody(
            session_id=session_id if isinstance(session_id, str) and session_id else None,
            message=message if isinstance(message, str) and message else response.text,
            import_code=code,
            retryable=(
                retryable
                if isinstance(retryable, bool)
                else (import_code_is_retryable(code) if code else transient)
            ),
            fix_commands=_fix_command_lines(fixes),
            error_id=error_id if isinstance(error_id, str) and error_id else None,
        )
    detail = body.get("detail") if isinstance(body, dict) else None
    if isinstance(detail, str) and detail:
        return _ImportErrorBody(message=detail, retryable=transient)
    if isinstance(detail, list):
        readable = _first_validation_message(detail)
        if readable is not None:
            return _ImportErrorBody(
                message=readable,
                import_code=ImportErrorCode.INVALID_REQUEST,
                retryable=False,
            )
    return _ImportErrorBody(
        message=response.text or f"HTTP {response.status_code}", retryable=transient
    )


# A field path longer than this reads worse than the bare message.
_MAX_VALIDATION_PATH_CHARS = 40


def _first_validation_message(detail: list[object]) -> str | None:
    """The first readable message of a FastAPI 422 ``detail`` list.

    E.g. ``items.0.response_id: String should have at most 64 characters``
    rather than the raw pydantic error list.
    """
    for entry in detail:
        if not isinstance(entry, dict):
            continue
        msg = entry.get("msg")
        if not isinstance(msg, str) or not msg:
            continue
        msg = msg.removeprefix("Value error, ")
        loc = entry.get("loc")
        # FastAPI prefixes body fields with "body"; a field named "body" stays.
        if isinstance(loc, list) and loc[:1] == ["body"]:
            loc = loc[1:]
        parts = [str(part) for part in loc] if isinstance(loc, list) else []
        path = ".".join(parts)
        if path and len(path) <= _MAX_VALIDATION_PATH_CHARS:
            return f"{path}: {msg}"
        return msg
    return None


def _echo_import_failure(prefix: str, outcome: _SessionImportResult) -> None:
    """Print one failed session: the reason, then any fix commands indented."""
    click.echo(f"{prefix}{outcome.message}", err=True)
    for command in outcome.fix_commands:
        click.echo(f"    {command}", err=True)


def _trimmed_note(result: _SessionImportResult) -> str:
    """`` (later N left out: too long to import in full)`` for a trimmed import."""
    if result.earlier_history_omitted:
        return " (earlier history left out: too long to import in full)"
    if result.later_history_omitted:
        return " (later history left out: too long to import in full)"
    if result.trimmed_item_count <= 0:
        return ""
    return f" (later {result.trimmed_item_count:,} left out: too long to import in full)"


_IMPORT_TRIMMED_NOTE = (
    "The full session was too large for the server, so only its history from the "
    "last compaction onward was imported."
)


def _unreadable_session_message(harness: str, session_id: str, exc: BaseException) -> str:
    """A one-line message for a transcript that failed to load.

    The exception text can hold local paths and parser internals, so only its kind is
    named.
    """
    from omnigent.session_import.models import IMPORT_SOURCE_LABELS, SessionReadBudgetError

    label = IMPORT_SOURCE_LABELS.get(harness, harness)
    if isinstance(exc, SessionReadBudgetError):
        # The file reads fine; the budget ends the read before any history.
        reason = "its history starts past how much of a transcript this import reads"
    elif isinstance(exc, UnicodeDecodeError):
        reason = "its transcript isn't valid UTF-8"
    elif isinstance(exc, (FileNotFoundError, PermissionError)):
        reason = f"its transcript file couldn't be opened ({type(exc).__name__})"
    elif isinstance(exc, OSError):
        reason = f"its transcript couldn't be read from disk ({type(exc).__name__})"
    else:
        reason = f"its transcript couldn't be parsed ({type(exc).__name__})"
    return f"Couldn't read {label} session {session_id}: {reason}."


def _import_rejected_as_too_large(response: httpx.Response) -> bool:
    """Whether the server, or a proxy in front of it, refused an import body as too large."""
    from omnigent.llms.errors import detect_request_size_overflow

    return response.status_code == 413 or detect_request_size_overflow(response.text) is not None


@cli.command("import")
@click.option(
    "--harness",
    type=click.Choice(
        ["all", "claude", "codex", "kimi", "kiro", "opencode", "pi", "qwen"],
        case_sensitive=False,
    ),
    required=True,
    help="Local coding harness that owns the source session, or 'all' (with --last) "
    "to import from every supported harness.",
)
@click.option(
    "--session",
    "source_session_id",
    default=None,
    metavar="SESSION_ID",
    help="Harness-native session ID to import. Mutually exclusive with --last.",
)
@click.option(
    "--last",
    "recent_session_count",
    type=click.IntRange(min=1, max=1000),
    default=None,
    metavar="N",
    help="Import the N most recently modified parent sessions (maximum 1000).",
)
@click.option(
    "--server",
    default=None,
    help=(
        "Omnigent server URL. Defaults to the configured server, an existing "
        "local server, or a newly started local server."
    ),
)
@click.option(
    "--force",
    is_flag=True,
    help="Replace a previously imported chat from the same harness session.",
)
@click.option(
    "--no-host",
    is_flag=True,
    help="Don't bind the imported chat to this machine; use for transcripts copied "
    "from another machine.",
)
@click.option(
    "--title",
    default=None,
    help="Title for the imported chat instead of the harness's own. Requires --session.",
)
@click.option(
    "--project",
    "project_id",
    default=None,
    metavar="PROJECT_ID",
    help="File the imported chats into this project, which you must own.",
)
@click.option(
    "--full-history",
    is_flag=True,
    help="Import a large Claude Code chat whole instead of from its last compaction. "
    "Its compactions are kept, so a resume still starts from the latest summary.",
)
def import_session_command(
    harness: str,
    source_session_id: str | None,
    recent_session_count: int | None,
    server: str | None,
    force: bool,
    no_host: bool,
    title: str | None,
    project_id: str | None,
    full_history: bool,
) -> None:
    """Import chats from supported local coding harnesses.

    The source transcript is converted to ordinary Omnigent items and stored
    as a normal session. Qwen, Kiro, and Kimi currently preserve visible
    messages but not native tool activity; OpenCode and Pi preserve exported
    tool activity. Use --session for one chat or --last for a bounded batch. A
    source session can only be imported once unless --force is used to replace
    the previous import.

    \b
    Examples:
      omnigent import --harness claude --session <session-id>
      omnigent import --harness codex --session <session-id>
      omnigent import --harness opencode --session <session-id>
      omnigent import --harness qwen --session <session-id>
      omnigent import --harness claude --last 10
      omnigent import --harness claude --session <session-id> --force
      omnigent import --harness claude --session <session-id> --title "Fix login" --project <id>
      omnigent import --harness claude --session <session-id> --full-history
    """
    import httpx

    from omnigent.chat import _remote_headers
    from omnigent.conversation_browser import conversation_url
    from omnigent.entities import NewConversationItem
    from omnigent.server_rejection import (
        ServerRejectionError,
        send_waiting_out_rate_limits,
        server_rejection,
        transient_server_error,
        transport_failure_of,
    )
    from omnigent.session_import import (
        ImportSource,
        SessionImportNotFoundError,
        from_last_compaction,
        import_item_payload,
    )
    from omnigent.session_import.errors import ImportErrorCode
    from omnigent.session_import.local import (
        list_recent_local_session_ids,
        list_recent_sessions_across_harnesses,
        load_local_session,
    )
    from omnigent.session_import.models import (
        IMPORT_SOURCE_LABELS,
        SessionImportEmptyError,
        SessionReadBudgetError,
    )

    if (source_session_id is None) == (recent_session_count is None):
        raise click.UsageError("Provide exactly one of --session or --last.")
    if title is not None and source_session_id is None:
        raise click.UsageError("--title requires --session (one title can't name a batch).")

    harness = harness.lower()
    all_harnesses = harness == "all"
    if all_harnesses and source_session_id is not None:
        raise click.UsageError(
            "--harness all requires --last (a session id belongs to one harness)."
        )

    is_batch = recent_session_count is not None
    # Each target is a (harness, session-id) pair so an "all" batch can span
    # harnesses; a single-harness run just yields one harness's ids.
    import_targets: list[tuple[ImportSource, str]] = []
    if recent_session_count is not None:
        if all_harnesses:
            # Merge every harness into one global recency order, keep the top N
            # (so "last N" is N total, not N per harness). Oldest first so the
            # newest import lands atop the sidebar.
            recent = list_recent_sessions_across_harnesses(limit=recent_session_count)
            import_targets = list(reversed(recent))
            for skipped_source, error_type in getattr(recent, "skipped_harnesses", ()):
                click.echo(
                    f"Warning: couldn't list local {skipped_source} sessions ({error_type}); "
                    "they were skipped.",
                    err=True,
                )
        else:
            src = cast(ImportSource, harness)
            try:
                recent_ids = list_recent_local_session_ids(src, limit=recent_session_count)
            except SessionImportNotFoundError as exc:
                raise _import_cli_error(str(exc)) from exc
            except Exception as exc:
                # Name only the kind: the exception text can hold local paths.
                label = IMPORT_SOURCE_LABELS.get(src, src)
                raise _import_cli_error(
                    f"Couldn't list local {label} sessions ({type(exc).__name__})."
                ) from exc
            import_targets = [(src, sid) for sid in reversed(recent_ids)]
        if not import_targets:
            scope = "any harness" if all_harnesses else harness
            raise _import_cli_error(f"No local {scope} parent sessions were found")
    else:
        assert source_session_id is not None
        import_targets = [(cast(ImportSource, harness), source_session_id)]

    cfg = _load_effective_config()
    base_url = _resolve_attach_server(server, cfg.get("server"))
    if base_url is None:
        base_url = ensure_local_omnigent_server().url
    base_url = base_url.rstrip("/")

    # If this machine is itself a host, bind the imported session to it so it
    # resumes where the transcript came from. Read-only: never mints an identity
    # on a machine that isn't already a host. Read from the effective config
    # path so an OMNIGENT_CONFIG_HOME override is honored. --no-host skips the
    # read so a transcript copied from another machine stays unbound.
    from omnigent.host.identity import load_host_identity_if_present

    host_identity = (
        None if no_host else load_host_identity_if_present(_effective_global_config_path())
    )
    # Set when the user interrupts a batch, so no import keeps waiting out a rate limit.
    stop = threading.Event()

    def _import_one(target: tuple[ImportSource, str]) -> _SessionImportResult:
        # Each target carries its own harness so an "all" batch can span them.
        current_source, sid = target
        try:
            imported = load_local_session(current_source, sid, full_history=full_history)
        except SessionImportEmptyError as exc:
            # Nothing to import (e.g. opened and closed without a prompt): a note, not a
            # failure, so it never fails the command on its own.
            return _SessionImportResult(
                sid,
                "empty",
                message=str(exc),
                raw_exc=exc,
                code=ImportErrorCode.SESSION_EMPTY,
                retryable=False,
            )
        except SessionImportNotFoundError as exc:
            return _SessionImportResult(
                sid, "load_error", message=str(exc), raw_exc=exc, retryable=False
            )
        except Exception as exc:  # noqa: BLE001 - one session's fault must not end the batch
            # A read fault may be transient; a parse fault won't change on retry.
            return _SessionImportResult(
                sid,
                "load_error",
                message=_unreadable_session_message(current_source, sid, exc),
                raw_exc=exc,
                # A read the budget ended gives the same result on a retry.
                retryable=isinstance(exc, OSError)
                and not isinstance(exc, (UnicodeDecodeError, SessionReadBudgetError)),
            )

        payload: dict[str, object] = {
            "source": imported.source,
            "external_session_id": imported.external_session_id,
            "workspace": imported.workspace,
            "title": imported.native_title if title is None else title,
            "archived": imported.archived,
            "force": force,
        }
        if host_identity is not None:
            payload["host_id"] = host_identity.host_id
        if project_id is not None:
            payload["project_id"] = project_id

        def _post(items: Sequence[NewConversationItem]) -> httpx.Response:
            request_body = {**payload, "items": [import_item_payload(item) for item in items]}
            # A 429 means the server didn't take the import, so re-sending it is safe.
            return send_waiting_out_rate_limits(
                lambda: httpx.post(
                    f"{base_url}/v1/imports",
                    json=request_body,
                    # Keyed by the host the import names, so this machine's imports reach
                    # the replica its host-mediated imports use and are serialized there.
                    headers=_remote_headers(
                        server_url=base_url,
                        host_id=host_identity.host_id if host_identity is not None else None,
                    ),
                    timeout=_IMPORT_REQUEST_TIMEOUT_S,
                ),
                stop=stop,
            )

        trimmed = imported.trimmed
        trimmed_item_count = imported.trimmed_item_count
        earlier_history_omitted = imported.earlier_history_omitted
        try:
            response = _post(imported.items)
            # A deployment's request-size cap can sit below the server's own limits.
            suffix: tuple[NewConversationItem, ...] | None = None
            if _import_rejected_as_too_large(response):
                # A compaction the item cap cut off is found in the full history instead.
                if imported.resend_items is not None:
                    suffix = imported.resend_items
                    trimmed_item_count = imported.resend_trimmed_item_count
                else:
                    suffix = from_last_compaction(imported.items)
            if suffix is not None:
                response = _post(suffix)
                trimmed = True
                # The resend starts at a compaction, which stands in for what came before it.
                earlier_history_omitted = False
        except httpx.RequestError as exc:
            # A dropped or failed connection is transient: report it as such, not as a
            # stale host.
            raw_exc: BaseException = exc
            if (transient := transport_failure_of(exc)) is not None:
                raw_exc = ServerRejectionError(transient)
                raw_exc.__cause__ = exc  # keeps the httpx error in the diagnostics log
            return _SessionImportResult(
                sid,
                "unreachable",
                message=f"Could not reach the Omnigent server: {exc}",
                raw_exc=raw_exc,
            )

        if response.is_error:
            rejection = server_rejection(response)
            if rejection is not None:
                # A limit the import couldn't wait out, or the ban.
                rejected = ServerRejectionError(rejection)
                return _SessionImportResult(
                    sid, "failed", message=rejected.message, raw_exc=rejected
                )
            error = _parse_import_error(response)
            message = f"Import failed ({response.status_code}): {error.message}"
            if error.error_id is not None and error.error_id not in message:
                message += f" (error ID: {error.error_id})"
            if (
                error.import_code is None
                and (transient := transient_server_error(response)) is not None
            ):
                # A gateway or unavailable server's answer says nothing about this session.
                # The text stays this session's line; a batch of only such failures still
                # exits as the server being unavailable.
                return _SessionImportResult(
                    sid,
                    "failed",
                    message=message,
                    raw_exc=ServerRejectionError(transient),
                    http_status=response.status_code,
                )
            # A 409 is a duplicate only when the server says so: by its import code,
            # or, before import codes, by its wording.
            duplicate = response.status_code == 409 and (
                error.import_code == ImportErrorCode.ALREADY_IMPORTED
                or (
                    error.import_code is None
                    and _LEGACY_DUPLICATE_RE.search(error.message) is not None
                )
            )
            status = "already" if duplicate else "failed"
            return _SessionImportResult(
                sid,
                status,
                link=(
                    conversation_url(base_url, error.session_id)
                    if duplicate and error.session_id
                    else None
                ),
                message=message,
                code=error.import_code,
                retryable=error.retryable,
                fix_commands=error.fix_commands,
                http_status=response.status_code,
            )

        try:
            result = response.json()
            session_id = result["session_id"]
            item_count = result["item_count"]
        except (AttributeError, KeyError, TypeError, ValueError) as exc:
            return _SessionImportResult(
                sid,
                "failed",
                message="Import returned an invalid server response",
                raw_exc=exc,
            )
        # Surface the browser URL, not the bare id, so the user can open the
        # imported session straight into the web (where it offers the resume
        # picker). Maps a Databricks API base to its workspace SPA link.
        return _SessionImportResult(
            sid,
            "imported",
            item_count=item_count,
            link=conversation_url(base_url, session_id),
            trimmed_item_count=trimmed_item_count,
            later_history_omitted=imported.later_history_omitted,
            earlier_history_omitted=earlier_history_omitted,
            trimmed=trimmed,
        )

    if not is_batch:
        result = _import_one(import_targets[0])
        if result.status == "imported":
            click.echo(
                f"Imported {result.item_count} item(s){_trimmed_note(result)} into {result.link}"
            )
            if result.trimmed:
                click.echo(_IMPORT_TRIMMED_NOTE)
            return
        if result.status == "already":
            # Re-running an import is the common case (and the batch path
            # already treats it as a skip), so it is not an error.
            where = f" as {result.link}" if result.link else ""
            click.echo(f"Already imported{where} (use --force to replace)")
            return
        if result.status == "empty":
            # Nothing to import is a note, not an error, so the command exits 0.
            click.echo(f"Nothing to import: {result.message}")
            return
        if result.status == "load_error":
            # A missing or unreadable session is a clean CLI error (a local fault, never a
            # stale host), not a crash report.
            if isinstance(result.raw_exc, SessionImportNotFoundError):
                raise _import_cli_error(str(result.raw_exc)) from result.raw_exc
            raise _import_cli_error(result.message or "Import failed") from result.raw_exc
        if isinstance(result.raw_exc, ServerRejectionError):
            raise result.raw_exc
        fixes = "".join(f"\n    {command}" for command in result.fix_commands)
        if result.http_status == 401:
            fixes += f"\n{_rejected_import_credential_hint(base_url)}"
        raise _import_cli_error(
            f"{result.message or 'Import failed'}{fixes}",
            host_related=_is_host_related_import_failure(result.code),
        )

    # Distinct sessions are independent conversations on the server (their own
    # ids, row locks, and position counters), so importing them concurrently
    # never contends. Resolve the remote auth token once up front to populate
    # the per-URL SDK cache before the workers fan out, rather than have each
    # worker cold-mint it in parallel.
    _remote_headers(server_url=base_url, host_id=None)
    results: dict[tuple[ImportSource, str], _SessionImportResult] = {}
    max_workers = min(len(import_targets), _IMPORT_BATCH_MAX_WORKERS)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {executor.submit(_import_one, target): target for target in import_targets}
        try:
            for future in concurrent.futures.as_completed(futures):
                target = futures[future]
                try:
                    results[target] = future.result()
                except Exception as exc:  # noqa: BLE001 - keep the batch summary
                    results[target] = _SessionImportResult(
                        target[1],
                        "failed",
                        message=f"Import failed unexpectedly ({type(exc).__name__}).",
                        raw_exc=exc,
                    )
        except BaseException:
            # Ctrl-C: start no queued import, and end the running ones' rate-limit waits.
            stop.set()
            executor.shutdown(wait=False, cancel_futures=True)
            raise

    # A per-session network failure (e.g. one large session's read timeout) is
    # reported and counted like any other failure so the rest of the batch still
    # imports; only the single-session path treats unreachable as fatal.
    imported_count = 0
    already_imported_count = 0
    skipped_count = 0
    failed_count = 0
    retryable_count = 0
    host_related = False
    credential_rejected = False
    # Report in the caller's requested order, not worker completion order.
    for target in import_targets:
        sid = target[1]
        outcome = results[target]
        if outcome.status == "imported":
            imported_count += 1
            click.echo(
                f"Imported {outcome.item_count} item(s){_trimmed_note(outcome)} from {sid} "
                f"into {outcome.link}"
            )
            if outcome.trimmed:
                click.echo(f"  {_IMPORT_TRIMMED_NOTE}")
        elif outcome.status == "already":
            already_imported_count += 1
            where = f" as {outcome.link}" if outcome.link else ""
            click.echo(f"Already imported {sid}{where}; skipped.")
        elif outcome.status == "empty":
            skipped_count += 1
            click.echo(f"Skipped {sid}: no history to import.")
        else:
            failed_count += 1
            if outcome.retryable:
                retryable_count += 1
            host_related = host_related or _is_host_related_import_failure(outcome.code)
            credential_rejected = credential_rejected or outcome.http_status == 401
            _echo_import_failure(f"Failed {sid}: ", outcome)

    click.echo(f"\nImported: {imported_count}")
    click.echo(f"Already imported: {already_imported_count}")
    if skipped_count:
        click.echo(f"Skipped (no history to import): {skipped_count}")
    click.echo(f"Failed: {failed_count}")
    if failed_count:
        rejections = [
            outcome.raw_exc
            for outcome in results.values()
            if isinstance(outcome.raw_exc, ServerRejectionError)
        ]
        if len(rejections) == failed_count:
            raise ServerRejectionError(
                rejections[-1].rejection, context=f"{failed_count} session(s) failed to import: "
            )
        if retryable_count:
            click.echo(
                "Run the same command again to retry; sessions already imported are skipped.",
                err=True,
            )
        credential_hint = (
            f"\n{_rejected_import_credential_hint(base_url)}" if credential_rejected else ""
        )
        raise _import_cli_error(
            f"{failed_count} session(s) failed to import{credential_hint}",
            host_related=host_related,
        )


def _render_usage(report: dict[str, Any], limit: int) -> None:  # type: ignore[explicit-any]
    """
    Print the usage report: a daily-rollup cost summary plus per-session detail.

    Styling routes through :mod:`omnigent.inner.ui` — the CLI palette SOT —
    so headers/borders use the brand semantic tokens (``omni.accent`` /
    ``omni.muted``) and adapt to light / dark terminals (no hard-coded colors).

    The per-session block mirrors the web session sidebar: an authoritative
    session total, then each model's recorded cost indented beneath. The
    per-model costs are shown faithfully and may not sum to the session total
    (native harnesses report one cumulative figure attributed to the active
    model — see :class:`omnigent.server.schemas.SessionUsage`).

    :param report: The decoded ``GET /v1/usage`` JSON body.
    :param limit: Maximum number of sessions to show.
    """
    from rich.markup import escape
    from rich.style import Style
    from rich.text import Text

    from omnigent.inner import ui

    # rich resolves a theme token combined with an attribute only via a Style
    # object or inline single-token markup, not a "bold omni.accent" style
    # string — so build the accent header style explicitly.
    accent_bold = ui.console.get_style("omni.accent") + Style(bold=True)

    def money(value: float) -> str:
        return f"${value:,.2f}"

    ui.console.print()
    ui.console.print(
        "[omni.muted]Costs are best-effort estimates; consult your provider for "
        "actual billing.[/omni.muted]"
    )
    ui.console.print()
    ui.console.print(Text("Summary", style=accent_bold))
    ui.kv("  Today", money(report.get("cost_today", 0.0)), label_width=15)
    ui.kv("  Last 7 days", money(report.get("cost_last_7d", 0.0)), label_width=15)
    ui.kv("  Last 30 days", money(report.get("cost_last_30d", 0.0)), label_width=15)
    ui.kv("  All time", money(report.get("total_cost_usd", 0.0)), label_width=15)
    ui.console.print()

    all_sessions = report.get("sessions", [])
    shown = all_sessions[:limit]
    # Empty base Text so the muted count hint doesn't inherit the accent.
    header = Text()
    header.append("Per session", style=accent_bold)
    header.append(f" (last {len(shown)})", style="omni.muted")
    ui.console.print(header)
    if not all_sessions:
        ui.console.print("  [omni.muted]No usage recorded yet.[/omni.muted]")
        return

    # Three columns: Session ID · Model · Cost. A single-model session fits on
    # one line; a multi-model session leaves the Model column blank on the
    # session line (id + bold authoritative total) and lists each model on its
    # own row beneath, cost muted to mark it as breakdown detail. The border
    # uses the shared muted token so it adapts to light / dark.
    tbl = Table(
        box=box.SIMPLE_HEAVY,
        show_edge=False,
        header_style="bold",
        border_style="omni.muted",
    )
    tbl.add_column("Session ID", style="omni.muted", no_wrap=True)
    tbl.add_column("Model", no_wrap=True)
    tbl.add_column("Cost", justify="right", no_wrap=True)
    for s in shown:
        sid = escape(str(s.get("id", "")))
        total = f"[bold]{money(s.get('cost_usd', 0.0))}[/bold]"
        # Dominant model first, so the biggest spend leads (cost desc).
        models = sorted((s.get("models") or {}).items(), key=lambda kv: kv[1], reverse=True)
        if len(models) <= 1:
            model_cell = escape(str(models[0][0])) if models else "[omni.muted]—[/omni.muted]"
            tbl.add_row(sid, model_cell, total)
        else:
            tbl.add_row(sid, "", total)
            for name, cost in models:
                tbl.add_row(
                    "",
                    escape(str(name)),
                    f"[omni.muted]{money(float(cost))}[/omni.muted]",
                )
    ui.console.print(tbl)


@cli.command("usage")
@click.option(
    "--limit",
    default=10,
    show_default=True,
    help="Number of most-recent sessions to show in the per-session table.",
)
@click.option(
    "--server",
    default=None,
    help=(
        "Omnigent server URL. "
        "Defaults to the configured server, or a local server already running."
    ),
)
@click.option(
    "--json",
    "as_json",
    is_flag=True,
    default=False,
    help="Emit the raw usage report as JSON instead of the table.",
)
def usage(limit: int, server: str | None, as_json: bool) -> None:
    """Show your Omnigent usage and costs.

    The summary is sourced from the per-user daily cost rollup, which
    attributes spend to the UTC calendar day it occurred on — so the
    windows reflect when spend actually happened, not just a session's
    last-activity time. Below it, the most-recent sessions are listed with
    each session's total and its per-model cost breakdown.

    \b
    Per-model costs are shown as recorded and may not sum to the session
    total: native harnesses report one cumulative session figure attributed
    to the active model, so a session that switched models mid-run shows a
    snapshot per model rather than each model's own spend (the same
    convention as the web session sidebar).

    \b
    Examples:
      omnigent usage
      omnigent usage --limit 25
      omnigent usage --json
    """

    from omnigent.chat import _remote_headers
    from omnigent.server_rejection import RateLimitRetryingClient

    cfg = _load_effective_config()
    base_url = _resolve_attach_server(server, cfg.get("server"))
    if base_url is None:
        startup = ensure_local_omnigent_server()
        base_url = startup.url
    base_url = base_url.rstrip("/")

    with RateLimitRetryingClient(
        base_url=base_url,
        headers=_remote_headers(server_url=base_url, host_id=None),
        timeout=60.0,
        trust_env=_trust_env_for(base_url),
    ) as client:
        resp = client.get("/v1/usage")
        resp.raise_for_status()
        report = resp.json()

    if as_json:
        click.echo(json.dumps(report, indent=2))
        return

    _render_usage(report, limit)


@cli.group("session", invoke_without_command=True)
@click.pass_context
def session(ctx: click.Context) -> None:
    """Manage Omnigent sessions.

    \b
    Examples:
      omnigent session create --agent claude -m "Fix the flaky test"
      omnigent session export --id conv_abc123
      omnigent session export --id conv_abc123 --output transcript.jsonl
      omnigent session export --id conv_abc123 --server https://myserver.com
      omnigent session delete --status failed --older-than 7d
    """
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


@session.command("export")
@click.option(
    "--id",
    "session_id",
    required=True,
    metavar="SESSION_ID",
    help="Session ID to export, e.g. conv_abc123.",
)
@click.option(
    "--output",
    "-o",
    "output",
    default=None,
    metavar="FILE",
    help="Output file path.  Defaults to <SESSION_ID>.jsonl in the current directory.",
)
@click.option(
    "--server",
    default=None,
    help=(
        "Omnigent server URL. "
        "Defaults to the configured server, or a local server already running."
    ),
)
def session_export(session_id: str, output: str | None, server: str | None) -> None:
    """Export a session transcript to a portable JSONL file.

    Each line of the output is a JSON object.  The first line carries
    the session metadata (``"record_type": "session_meta"``); every
    subsequent line is one conversation item
    (``"record_type": "item"``).  The file preserves full turn order
    and is independent of ``omnigent import``, which reads native harness history.

    \b
    Examples:
      omnigent session export --id conv_abc123
      omnigent session export --id conv_abc123 --output my_session.jsonl
      omnigent session export --id conv_abc123 --server https://myserver.com
    """

    from omnigent.chat import _remote_headers
    from omnigent.server_rejection import RateLimitRetryingClient

    cfg = _load_effective_config()
    resolved_server = _resolve_attach_server_url(server, cfg.get("server"))
    if resolved_server is None:
        startup = ensure_local_omnigent_server()
        resolved_server = ServerUrl(startup.url)

    base_url = resolved_server.api_base
    out_path = Path(output) if output else Path(f"{session_id}.jsonl")

    with RateLimitRetryingClient(
        base_url=base_url,
        headers=_remote_headers(
            server_url=base_url,
            host_id=None,
            org_id=resolved_server.org_id,
        ),
        timeout=30.0,
        trust_env=_trust_env_for(base_url),
    ) as client:
        # Fetch session metadata (items fetched separately via pagination).
        resp = client.get(
            f"/v1/sessions/{session_id}",
            params={"include_items": "false", "include_liveness": "false"},
        )
        if resp.status_code == 404:
            raise click.ClickException(f"Session {session_id!r} not found.")
        resp.raise_for_status()
        session_data = resp.json()

        n_items = 0
        with out_path.open("w", encoding="utf-8") as fh:
            # First line: session metadata.
            meta_record = {"record_type": "session_meta", **session_data}
            fh.write(json.dumps(meta_record) + "\n")

            # Remaining lines: items in ascending order, paginated.
            after: str | None = None
            while True:
                params: dict[str, str | int] = {"limit": 500, "order": "asc"}
                if after:
                    params["after"] = after
                items_resp = client.get(f"/v1/sessions/{session_id}/items", params=params)
                items_resp.raise_for_status()
                page = items_resp.json()
                for item in page["data"]:
                    item_record = {"record_type": "item", **item}
                    fh.write(json.dumps(item_record) + "\n")
                    n_items += 1
                if not page.get("has_more"):
                    break
                after = page.get("last_id")

    click.echo(f"Exported {n_items} item(s) from {session_id} to {out_path}")


# Fields on an exported item that belong to the store/envelope, not the typed
# ``data`` payload — dropped before rebuilding the item for re-append.
_IMPORT_ITEM_ENVELOPE_FIELDS = frozenset(
    {"record_type", "id", "type", "status", "response_id", "created_by"}
)


def _import_agent_aliased_types() -> frozenset[str]:
    """
    Return the item types whose ``agent`` field serializes as ``model``.

    ``to_api_dict`` renders items with ``by_alias=True``, so a data model with
    ``agent: ... = Field(serialization_alias="model")`` exports ``agent`` as
    ``model``. On import that must be reversed — but ONLY for those types.
    Other types (``compaction``, ``routing_decision``) carry a genuine ``model``
    field that must be left alone; ``routing_decision`` even has both ``model``
    and ``agent``. Derive the set from the field definitions so it can't drift
    if aliases are added or removed.

    :returns: Item-type strings whose ``model`` export must map back to
        ``agent`` on import, e.g. ``{"message", "function_call", ...}``.
    """
    from omnigent.entities.conversation import ITEM_TYPE_TO_DATA_CLS

    aliased: set[str] = set()
    for item_type, cls in ITEM_TYPE_TO_DATA_CLS.items():
        field = cls.model_fields.get("agent")
        if field is not None and field.serialization_alias == "model":
            aliased.add(item_type)
    return frozenset(aliased)


def _import_item_payload(item: Mapping[str, object]) -> dict[str, object]:
    """
    Rebuild one exported item into a ``{"type", "data"}`` create payload.

    Strips envelope fields the server reassigns, reverses the ``agent``→
    ``model`` serialization alias (only for the types that carry it), and
    validates the result with :func:`parse_item_data` so a malformed item
    fails loud client-side before the create request.

    :param item: One ``record_type == "item"`` object from an export JSONL.
    :returns: A ``SessionEventInput``-shaped dict for ``initial_items``.
    :raises click.ClickException: If the item has no ``type`` or its payload
        does not validate for that type.
    """
    from omnigent.entities.conversation import parse_item_data

    item_type = item.get("type")
    if not isinstance(item_type, str) or not item_type:
        raise click.ClickException(f"Export item is missing a 'type': {item!r}")
    raw = {key: value for key, value in item.items() if key not in _IMPORT_ITEM_ENVELOPE_FIELDS}
    # Reverse the agent→model alias only for types that actually use it, so a
    # genuine ``model`` field on other types (compaction, routing_decision) is
    # preserved rather than corrupted.
    if item_type in _import_agent_aliased_types() and "model" in raw:
        raw["agent"] = raw.pop("model")
    try:
        parse_item_data(item_type, raw)
    except (TypeError, ValueError) as exc:
        raise click.ClickException(
            f"Export contains an invalid {item_type!r} item: {exc}"
        ) from exc
    return {"type": item_type, "data": raw}


@session.command("import")
@click.option(
    "--input",
    "-i",
    "input_path",
    required=True,
    metavar="FILE",
    help="Path to a JSONL file produced by 'omnigent session export'.",
)
@click.option(
    "--title",
    default=None,
    help="Override the imported session title (defaults to the exported title).",
)
@click.option(
    "--server",
    default=None,
    help=(
        "Omnigent server URL. "
        "Defaults to the configured server, or a local server already running."
    ),
)
def session_import(input_path: str, title: str | None, server: str | None) -> None:
    """Import a session transcript from a portable JSONL file.

    The inverse of ``omnigent session export``: reads the ``session_meta`` +
    ``item`` lines and recreates the conversation on the target server as a new
    session (a fresh conversation id each time). Distinct from ``omnigent
    import``, which reads native harness history rather than an export file.

    The session is created as history-only (no runner is launched); open it in
    the UI or resume it to continue. Note: per-turn ``response_id`` grouping is
    not preserved — replayed items are seeded under a single response id — and
    item authorship is re-attributed to the importing user (original
    ``created_by`` is not carried over).

    A session from a native harness with an import source is labeled as an
    import, so the unbound copy reads offline and the web UI offers to
    reconnect it (a host picker for Claude, Codex, Pi, and OpenCode). Harnesses
    that carry fork history (Claude, Codex, Pi, Qwen, and OpenCode) also keep
    the conversation on first launch; Kimi and Kiro start fresh.

    \b
    Examples:
      omnigent session import -i my_session.jsonl
      omnigent session import -i my_session.jsonl --title "Repro of ES-2065116"
      omnigent session import -i my_session.jsonl --server https://myserver.com
    """

    from omnigent.chat import _remote_headers
    from omnigent.db.utils import builtin_agent_id
    from omnigent.harness_capabilities import ForkHistory
    from omnigent.harness_plugins import harness_capabilities
    from omnigent.native.native_coding_agents import native_coding_agent_for_harness
    from omnigent.server_rejection import (
        RateLimitRetryingClient,
        ServerRejectionError,
        server_rejection,
    )
    from omnigent.session_import.models import IMPORT_SOURCE_LABEL_KEY, ImportSource
    from omnigent.stores.conversation_store import FORK_CARRY_HISTORY_LABEL_KEY

    src_path = Path(input_path)
    if not src_path.is_file():
        raise click.ClickException(f"Import file not found: {input_path}")

    meta: _JsonObject | None = None
    items: list[_JsonObject] = []
    with src_path.open("r", encoding="utf-8") as fh:
        for line_no, line in enumerate(fh, start=1):
            line = line.strip()
            if not line:
                continue
            try:
                record_value: object = json.loads(line)
            except ValueError as exc:
                raise click.ClickException(
                    f"{input_path}:{line_no}: not valid JSON ({exc})."
                ) from exc
            if not isinstance(record_value, dict) or not all(
                isinstance(key, str) for key in record_value
            ):
                raise click.ClickException(f"{input_path}:{line_no}: expected a JSON object.")
            record = cast(_JsonObject, record_value)
            kind = record.get("record_type")
            if kind == "session_meta":
                meta = record
            elif kind == "item":
                items.append(record)
            # Unknown record_type lines are ignored for forward compatibility.

    if meta is None:
        raise click.ClickException(
            f"{input_path}: no 'session_meta' line found — is this a session export?"
        )
    if not items:
        raise click.ClickException(f"{input_path}: no 'item' lines to import.")

    initial_items = [_import_item_payload(item) for item in items]

    # Agent binding: reuse the exported agent_id when it exists on the target
    # server; otherwise fall back to the built-in native agent for the export's
    # harness (mirrors the /v1/imports fallback).
    exported_agent_value = meta.get("agent_id")
    exported_agent_id = exported_agent_value if isinstance(exported_agent_value, str) else None
    harness_value = meta.get("harness") or meta.get("harness_override")
    harness = harness_value if isinstance(harness_value, str) else None
    fallback_agent_id: str | None = None
    native_agent = native_coding_agent_for_harness(harness)
    if native_agent is not None:
        fallback_agent_id = builtin_agent_id(native_agent.agent_name)
    # The source label makes the unbound copy read offline so the web UI offers
    # to reconnect it; carry-history, for harnesses that can carry fork history,
    # makes the first native launch reuse the copied items instead of starting fresh.
    labels: dict[str, str] = {}
    if native_agent is not None and native_agent.key in get_args(ImportSource):
        labels[IMPORT_SOURCE_LABEL_KEY] = native_agent.key
        caps = harness_capabilities().get(native_agent.harness)
        if caps is not None and caps.fork_history is not ForkHistory.NONE:
            labels[FORK_CARRY_HISTORY_LABEL_KEY] = "1"

    cfg = _load_effective_config()
    base_url = _resolve_attach_server(server, cfg.get("server"))
    if base_url is None:
        base_url = ensure_local_omnigent_server().url
    base_url = base_url.rstrip("/")

    exported_title = meta.get("title")
    resolved_title = (
        title
        if title is not None
        else (exported_title if isinstance(exported_title, str) else None)
    )

    def _create(agent_id: str, client: httpx.Client) -> httpx.Response:
        body: dict[str, object] = {
            "agent_id": agent_id,
            "initial_items": initial_items,
            # Explicitly external with no host_id so the server seeds
            # initial_items as history-only and launches no runner.
            "host_type": "external",
        }
        if resolved_title:
            body["title"] = resolved_title
        if labels:
            body["labels"] = labels
        for key in (
            "workspace",
            "harness_override",
            "model_override",
            "reasoning_effort",
            "cost_control_mode_override",
            "terminal_launch_args",
        ):
            value = meta.get(key)
            if value is not None:
                body[key] = value
        return client.post("/v1/sessions", json=body)

    with RateLimitRetryingClient(
        base_url=base_url,
        headers=_remote_headers(server_url=base_url, host_id=None),
        timeout=120.0,
        trust_env=_trust_env_for(base_url),
    ) as client:
        candidates = [a for a in (exported_agent_id, fallback_agent_id) if a]
        if not candidates:
            raise click.ClickException(
                "Could not resolve an agent to bind: the export has no agent_id "
                f"and harness {harness!r} has no built-in native agent. "
                "Register the agent on the target server, then retry."
            )
        resp: httpx.Response | None = None
        for idx, agent_id in enumerate(candidates):
            resp = _create(agent_id, client)
            if resp.status_code == 404 and idx + 1 < len(candidates):
                # Exported agent absent on this server — try the native fallback.
                continue
            break
        assert resp is not None
        if (rejection := server_rejection(resp)) is not None:
            raise ServerRejectionError(rejection)
        if resp.status_code == 404:
            raise click.ClickException(
                f"Agent not found on server for import (tried {candidates}). "
                "Register the agent on the target server, then retry."
            )
        if resp.status_code >= 400:
            raise click.ClickException(
                f"Failed to import session ({resp.status_code}): {resp.text[:500]}"
            )
        created_value: object = resp.json()
        if not isinstance(created_value, dict) or not all(
            isinstance(key, str) for key in created_value
        ):
            raise click.ClickException("Session import returned a malformed response.")
        created = cast(_JsonObject, created_value)

    new_id = created.get("id") or created.get("session_id")
    click.echo(f"Imported {len(initial_items)} item(s) into {new_id}")


@session.command("create")
@click.option(
    "--agent",
    default=None,
    metavar="NAME",
    help="Native agent to run, as `omnigent <agent>` names it, e.g. claude or codex.",
)
@click.option(
    "--agent-id",
    default=None,
    metavar="AGENT_ID",
    help="Run a registered agent by id instead of a native one.",
)
@click.option("--title", default=None, help="Session title.")
@click.option(
    "--project-id",
    default=None,
    metavar="PROJECT_ID",
    help="File the session in this project. Its saved agent and workspace apply "
    "unless you pass --agent/--agent-id or --workspace.",
)
@click.option("--model", default=None, help="Model for the session, e.g. claude-sonnet-4-6.")
@click.option("--reasoning-effort", default=None, help="Reasoning effort, e.g. high.")
@click.option(
    "--permission-mode",
    default=None,
    help="Permission mode in the agent's own terms, e.g. auto for Claude. Modes "
    "that skip approval are refused.",
)
@click.option(
    "--workspace",
    default=None,
    metavar="DIR|REPO",
    help="Directory the session works in. Defaults to the project's saved "
    "workspace, else the current directory. With --host-type managed: a git "
    "repository URL to clone, optionally with #<branch>; without it the sandbox "
    "starts empty.",
)
@click.option(
    "--host-id",
    default=None,
    metavar="HOST_ID",
    help="Run on another connected host you own instead of this machine. Needs "
    "--workspace, an absolute path on that host. With --host-type managed: an "
    "unused id (32 lowercase hex characters) for the new sandbox host.",
)
@click.option(
    "--host-type",
    type=click.Choice(["external", "managed"]),
    default="external",
    show_default=True,
    help="external runs on a connected host; managed runs in a sandbox the server provisions.",
)
@click.option(
    "--sandbox-provider",
    default=None,
    metavar="NAME",
    help="Sandbox provider for --host-type managed, e.g. modal. Defaults to the server's first.",
)
@click.option(
    "--mcp-service",
    "mcp_services",
    multiple=True,
    metavar="SERVICE_ID",
    help="Enable a server-configured MCP registry service; repeat for several. "
    "List them with GET /v1/mcp-registry/services.",
)
@click.option("-m", "--message", default=None, help="First message to queue.")
@click.option(
    "--message-file",
    type=click.File("r", encoding="utf-8"),
    default=None,
    help="Read the first message from FILE ('-' for stdin).",
)
@click.option(
    "--server",
    default=None,
    help="Omnigent server URL. Defaults to the configured server, or a local one.",
)
@click.option("--json", "json_output", is_flag=True, help="Print the result as JSON.")
def session_create(
    agent: str | None,
    agent_id: str | None,
    title: str | None,
    project_id: str | None,
    model: str | None,
    reasoning_effort: str | None,
    permission_mode: str | None,
    workspace: str | None,
    host_id: str | None,
    host_type: Literal["external", "managed"],
    sandbox_provider: str | None,
    mcp_services: tuple[str, ...],
    message: str | None,
    message_file: TextIO | None,
    server: str | None,
    json_output: bool,
) -> None:
    """Create a session without a terminal, queue its first message, and print its id.

    The session runs on this machine's host, which is started if needed, unless
    --host-id names another connected host you own or --host-type managed asks
    the server to provision a sandbox for it. It is created as you, the
    same as starting a session in the web UI, so the server's host, workspace
    and permission-mode checks apply. The command exits once the message is
    queued; open the session in the web UI or with `omnigent claude --resume`
    to follow it.

    \b
    Examples:
      omnigent session create --agent claude --title "Fix flaky test" -m "Fix tests/test_x.py"
      omnigent session create --agent codex --project-id proj_123 --message-file task.md
      id=$(omnigent session create --agent claude --permission-mode auto --message-file -)
      omnigent session create --agent-id ag_123 --host-type managed --workspace https://github.com/org/repo#main
      omnigent session create --agent claude --mcp-service github --mcp-service jira -m "Triage"
    """

    from omnigent.chat import _remote_headers
    from omnigent.server_rejection import RateLimitRetryingClient
    from omnigent.session_create_cli import (
        ScriptedSession,
        create_session,
        managed_sandbox_host_id,
        project_has_saved_workspace,
        queue_message,
        read_server_info,
        resolve_agent_id,
        wait_for_local_host,
    )

    if message is not None and message_file is not None:
        raise click.UsageError("Pass --message or --message-file, not both.")
    text = message_file.read() if message_file is not None else message
    if text is not None and not text.strip():
        raise click.UsageError("The first message is empty.")
    resolved_agent_id = resolve_agent_id(agent=agent, agent_id=agent_id, project_id=project_id)
    managed = host_type == "managed"
    if managed:
        if host_id is not None and not re.fullmatch(r"[0-9a-f]{32}", host_id):
            raise click.UsageError(
                "--host-id for --host-type managed must be 32 lowercase hex characters."
            )
        if workspace is not None:
            from omnigent.server.managed_hosts import parse_repo_workspace

            try:
                parse_repo_workspace(workspace)
            except ValueError as exc:
                raise click.UsageError(
                    "--host-type managed takes a git repository URL as --workspace, "
                    f"optionally with #<branch>: {exc}"
                ) from exc
    else:
        if sandbox_provider is not None:
            raise click.UsageError("--sandbox-provider needs --host-type managed.")
        if host_id is not None and workspace is None:
            raise click.UsageError("--host-id needs --workspace, an absolute path on that host.")
        if host_id is not None and workspace is not None and not workspace.startswith("/"):
            raise click.UsageError("--workspace must be an absolute path on the --host-id host.")
        if host_id is None and workspace is not None:
            workspace = str(Path(workspace).expanduser().resolve())

    cfg = _load_effective_config()
    if host_id is None and not managed:
        from omnigent.host.identity import load_or_create_host_identity

        # Running here needs this machine's host daemon connected to the server.
        base_url = _ensure_backend(server if server is not None else cfg.get("server"))
        host_id = load_or_create_host_identity().host_id
        wait_for_local_host(
            base_url.rstrip("/"),
            _remote_headers(server_url=base_url.rstrip("/"), host_id=host_id),
            host_id,
        )
    else:
        attach_url = _resolve_attach_server(server, cfg.get("server"))
        if attach_url is None and managed:
            attach_url = ensure_local_omnigent_server().url
        if attach_url is None:
            raise click.ClickException(
                "No Omnigent server to create the session on: pass --server, or set "
                "the server in your config."
            )
        base_url = attach_url
    base_url = base_url.rstrip("/")

    with RateLimitRetryingClient(
        base_url=base_url,
        # Session requests must reach the replica holding the host's tunnel.
        headers=_remote_headers(server_url=base_url, host_id=host_id),
        trust_env=_trust_env_for(base_url),
    ) as client:
        initial_message: str | None = None
        if managed:
            info = read_server_info(client)
            host_id = managed_sandbox_host_id(info, host_id)
            client.headers.update(_remote_headers(server_url=base_url, host_id=host_id))
            if info.get("durable_initial_input") is True:
                initial_message = text
        elif workspace is None and (
            project_id is None or not project_has_saved_workspace(client, project_id)
        ):
            workspace = str(Path.cwd().resolve())
        spec = ScriptedSession(
            agent_id=resolved_agent_id,
            host_id=host_id,
            workspace=workspace,
            title=title,
            project_id=project_id,
            model=model,
            reasoning_effort=reasoning_effort,
            permission_mode=permission_mode,
            host_type=host_type,
            sandbox_provider=sandbox_provider,
            initial_message=initial_message,
            mcp_registry_services=mcp_services,
        )
        session_id = create_session(client, spec)

        def _report(message_queued: bool) -> None:
            if not json_output:
                click.echo(session_id)
                return
            from omnigent.conversation_browser import conversation_url

            result = {
                "session_id": session_id,
                "url": conversation_url(base_url, session_id),
                "message_queued": message_queued,
            }
            click.echo(json.dumps(result))

        try:
            if text is not None and initial_message is None:
                queue_message(client, session_id, text)
        except click.ClickException:
            # Name the half-created session on stdout so a script can clean it up.
            _report(False)
            raise
    _report(text is not None)


@session.command("send")
@click.option(
    "--server",
    default=None,
    help=(
        "Omnigent server URL. Defaults to the configured server "
        "(OMNIGENT_SERVER or the URL from `omnigent login`)."
    ),
)
@click.option(
    "--wait/--no-wait",
    "wait",
    default=False,
    help="Poll the session until the turn completes, then print the reply.",
)
@click.option(
    "--timeout",
    "timeout_s",
    default=180,
    metavar="SECONDS",
    help="Max seconds to wait when --wait is set (default 180).",
)
@click.argument("session_id", metavar="SESSION_ID")
@click.argument("text", metavar="TEXT", nargs=-1, required=True)
def session_send(
    server: str | None,
    wait: bool,
    timeout_s: int,
    session_id: str,
    text: tuple[str, ...],
) -> None:
    """Send a user message to a RUNNING session and steer its next turn.

    The message is queued on the server (the same path the web UI uses),
    so the session's harness picks it up on its next turn boundary. Use
    --wait to block until the session goes idle, then print the assistant
    reply that landed after the message.

    \b
    Examples:
      omnigent session send conv_abc123 "run the tests and summarize"
      omnigent session send --wait conv_abc123 "what changed?"
    """
    import os as _os
    import time as _time

    import httpx

    from omnigent.chat import _remote_headers
    from omnigent.native.native_terminal import url_component
    from omnigent.session_create_cli import queue_message_for_send

    message = " ".join(text)
    resolved = (
        server or _os.environ.get("OMNIGENT_SERVER") or _load_effective_config().get("server")
    )
    if not resolved:
        raise click.ClickException(
            "No Omnigent server configured. Pass --server, set OMNIGENT_SERVER, "
            "or run `omnigent login <url>`."
        )
    base = str(resolved).rstrip("/")
    headers = _remote_headers(base, host_id=None)
    from omnigent.server_rejection import send_waiting_out_rate_limits

    session_path = url_component(session_id)
    with httpx.Client(
        base_url=base, headers=headers, timeout=30, trust_env=_trust_env_for(base)
    ) as client:
        # Record the transcript cursor BEFORE sending, so --wait only reads
        # items that arrive after this message. A stale prior assistant reply
        # (from before the send) can never be mistaken for the new one.
        cursor = ""
        try:
            probe = send_waiting_out_rate_limits(
                lambda: client.get(
                    f"/v1/sessions/{session_path}/items",
                    params={"limit": 1, "order": "desc"},
                    timeout=15,
                ),
                method="GET",
            )
            if probe.status_code == 200:
                cursor = probe.json().get("first_id") or ""
        except (httpx.HTTPError, ValueError):
            cursor = ""

        queue_message_for_send(client, session_path, message)
        click.echo(f"queued: {session_id}")
        if not wait:
            return

        deadline = _time.monotonic() + timeout_s
        while _time.monotonic() < deadline:
            _time.sleep(3)
            try:
                # Finish on the session's status, not on the first assistant
                # text: the turn is done when the session leaves the mid-turn
                # statuses ("running" / "waiting") for "idle" or "failed".
                snap = send_waiting_out_rate_limits(
                    lambda: client.get(f"/v1/sessions/{session_path}", timeout=15),
                    method="GET",
                )
                snap.raise_for_status()
                status = snap.json().get("status")
                if status in ("idle", "failed"):
                    break
            except (httpx.HTTPError, KeyError, ValueError):
                continue

        # Read only the items after the pre-send cursor and print the last
        # assistant message among them.
        try:
            params = {"limit": 1000, "order": "asc", "type": "message"}
            if cursor:
                params["after"] = cursor
            resp = send_waiting_out_rate_limits(
                lambda: client.get(
                    f"/v1/sessions/{session_path}/items", params=params, timeout=15
                ),
                method="GET",
            )
            resp.raise_for_status()
            items = resp.json().get("data", [])
        except (httpx.HTTPError, KeyError, ValueError):
            items = []
        reply = None
        for item in items:
            if item.get("role") == "assistant":
                reply = item
        if reply is not None:
            for block in reply.get("content") or []:
                if isinstance(block, dict) and block.get("text"):
                    click.echo(block["text"])
            return
    raise click.ClickException(
        f"the session did not settle with an assistant reply within {timeout_s}s"
    )


_AGE_UNIT_SECONDS = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def _parse_age(value: str) -> int:
    """
    Parse an ``--older-than`` age such as ``"7d"`` into seconds.

    :param value: A positive whole number followed by ``s``, ``m``, ``h``,
        ``d`` or ``w``, e.g. ``"12h"``.
    :returns: The age in seconds, e.g. ``43200`` for ``"12h"``.
    :raises click.BadParameter: If the value has no known unit or no
        positive count.
    """
    count, unit = value[:-1], value[-1:].lower()
    if unit not in _AGE_UNIT_SECONDS or not count.isdigit() or int(count) == 0:
        raise click.BadParameter(
            f"{value!r} is not an age like 30m, 12h, 7d or 2w.", param_hint="--older-than"
        )
    return int(count) * _AGE_UNIT_SECONDS[unit]


@contextlib.contextmanager
def _session_api_client(server: str | None) -> Iterator[Any]:  # type: ignore[explicit-any]  # httpx imported lazily
    """Yield an authenticated client for ``/v1/sessions`` on the resolved server."""
    from omnigent.chat import _remote_headers
    from omnigent.server_rejection import RateLimitRetryingClient

    resolved = _resolve_attach_server_url(server, _load_effective_config().get("server"))
    if resolved is None:
        resolved = ServerUrl(ensure_local_omnigent_server().url)
    base_url = resolved.api_base
    with RateLimitRetryingClient(
        base_url=base_url,
        headers=_remote_headers(server_url=base_url, host_id=None, org_id=resolved.org_id),
        timeout=90.0,
        trust_env=_trust_env_for(base_url),
    ) as client:
        yield client


def _api_error_message(resp: Any) -> str:  # type: ignore[explicit-any]  # httpx.Response
    """The server's error message for a failed response, or its status line."""
    try:
        body = resp.json()
        message = body.get("error", {}).get("message") or body.get("detail")
    except (ValueError, AttributeError):  # non-JSON, or JSON of an unexpected shape
        message = None
    return str(message) if message else f"HTTP {resp.status_code}"


def _list_owned_sessions(  # type: ignore[explicit-any]  # httpx client imported lazily
    client: Any,
    *,
    project: str | None,
    title: str | None,
    include_archived: bool,
) -> list[dict[str, Any]]:  # type: ignore[explicit-any]  # JSON rows
    """
    Fetch every top-level session the caller owns that matches the server-side filters.

    :param client: Client from :func:`_session_api_client`.
    :param project: Project name to match, ``""`` for unfiled sessions, or
        ``None`` for any project.
    :param title: Case-insensitive title substring, or ``None``.
    :param include_archived: Whether archived sessions are included.
    :returns: Session list rows, newest first.
    :raises click.ClickException: If a page request fails.
    """
    params: dict[str, str | int] = {
        "limit": 200,
        "kind": "default",
        "visibility": "mine",
        "include_archived": "true" if include_archived else "false",
    }
    if project is not None:
        params["project"] = project
    if title:
        params["search_query"] = title
        params["search_scope"] = "title"
    rows: list[dict[str, Any]] = []  # type: ignore[explicit-any]  # JSON rows
    after: str | None = None
    while True:
        resp = client.get("/v1/sessions", params={**params, **({"after": after} if after else {})})
        if not resp.is_success:
            raise click.ClickException(f"Could not list sessions: {_api_error_message(resp)}")
        page = resp.json()
        rows.extend(page.get("data", []))
        after = page.get("last_id")
        if not page.get("has_more") or after is None:
            return rows


def _select_sessions_to_delete(  # type: ignore[explicit-any]  # JSON rows
    rows: Sequence[Mapping[str, Any]],
    *,
    statuses: Sequence[str],
    older_than_s: int | None,
    now: float,
) -> list[Mapping[str, Any]]:  # type: ignore[explicit-any]  # JSON rows
    """
    Keep the rows matching ``--status`` and ``--older-than``.

    Running sessions are kept only when ``statuses`` names ``running``, so a
    broad filter never stops live work.

    :param rows: Session list rows from :func:`_list_owned_sessions`.
    :param statuses: Statuses to match, e.g. ``["failed"]``; empty matches
        every status except ``running``.
    :param older_than_s: Minimum seconds since the session's last update,
        or ``None`` for any age.
    :param now: Current Unix time in seconds.
    :returns: The matching rows, in input order.
    """
    selected = []
    for row in rows:
        status = row.get("status")
        if statuses and status not in statuses:
            continue
        if not statuses and status == "running":
            continue
        if older_than_s is not None and now - int(row.get("updated_at", now)) < older_than_s:
            continue
        selected.append(row)
    return selected


def _describe_session_row(row: Mapping[str, Any], now: float) -> str:  # type: ignore[explicit-any]  # JSON row
    """One preview line: id, status, time since the last update, and title."""
    idle_s = max(0, int(now - int(row.get("updated_at", now))))
    if idle_s >= 86400:
        age = f"{idle_s // 86400}d"
    elif idle_s >= 3600:
        age = f"{idle_s // 3600}h"
    else:
        age = f"{idle_s // 60}m"
    session_id, status = row.get("id", "?"), row.get("status", "?")
    return f"  {session_id:<32} {status:<8} {age:>5}  {row.get('title') or ''}"


def _delete_sessions(  # type: ignore[explicit-any]  # httpx client imported lazily
    client: Any, session_ids: Sequence[str], *, delete_branch: bool
) -> None:
    """
    Delete each session, report each result, and fail if any delete failed.

    A session the server no longer has counts as skipped, not failed.

    :param client: Client from :func:`_session_api_client`.
    :param session_ids: Sessions to delete, e.g. ``["conv_abc123"]``.
    :param delete_branch: Also remove each session's server-created
        worktree and branch.
    :raises click.ClickException: If at least one delete failed.
    """
    from omnigent.harnesses.claude_native.bridge import url_component

    params = {"delete_branch": "true"} if delete_branch else None
    deleted = skipped = failed = 0
    for session_id in session_ids:
        resp = client.delete(f"/v1/sessions/{url_component(session_id)}", params=params)
        if resp.is_success:
            deleted += 1
            click.echo(f"Deleted {session_id}")
        elif resp.status_code == 404:
            skipped += 1
            click.echo(f"Skipped {session_id}: not found")
        else:
            failed += 1
            click.echo(f"Failed {session_id}: {_api_error_message(resp)}", err=True)
    summary = f"Deleted {deleted}, skipped {skipped}, failed {failed}."
    if failed:
        raise click.ClickException(summary)
    click.echo(summary)


def _can_show_picker() -> bool:
    """Whether stdin and stdout are both a terminal, so a full-screen list can run."""
    return sys.stdin.isatty() and sys.stdout.isatty()


def _pick_sessions_to_delete(  # type: ignore[explicit-any]  # JSON rows
    rows: Sequence[Mapping[str, Any]], now: float
) -> list[str] | None:
    """
    Let the user tick sessions to delete in a full-screen checkbox list.

    :param rows: Candidate session rows, shown in order.
    :param now: Current Unix time in seconds, for each row's idle time.
    :returns: The ticked session ids, in list order; ``None`` on cancel.
    """
    from prompt_toolkit.shortcuts import checkboxlist_dialog
    from prompt_toolkit.styles import Style

    from omnigent._terminal_picker_theme import PICKER_ACCENT

    chosen: list[str] | None = checkboxlist_dialog(
        title="Delete sessions",
        text="Space ticks a session. Tab moves to the buttons. Nothing is deleted until Delete.",
        ok_text="Delete",
        values=[(str(row["id"]), _describe_session_row(row, now).strip()) for row in rows],
        style=Style.from_dict({"checkbox-selected": f"{PICKER_ACCENT} bold"}),
    ).run()
    return chosen


@session.command("delete")
@click.argument("session_ids", nargs=-1, metavar="[SESSION_ID]...")
@click.option(
    "--project",
    default=None,
    metavar="NAME",
    help='Only sessions in this project; "" matches sessions in no project.',
)
@click.option(
    "--status",
    "statuses",
    multiple=True,
    type=click.Choice(["idle", "waiting", "failed", "running"]),
    help="Only sessions with this status. Repeat for more than one. "
    "Running sessions are matched only when named.",
)
@click.option(
    "--older-than",
    default=None,
    metavar="AGE",
    help="Only sessions with no activity for AGE, e.g. 30m, 12h, 7d or 2w.",
)
@click.option("--title", default=None, help="Only sessions whose title contains this text.")
@click.option("--include-archived", is_flag=True, help="Also match archived sessions.")
@click.option(
    "--delete-branch",
    is_flag=True,
    help="Also remove the git worktree and branch the server created for each session.",
)
@click.option(
    "--pick",
    is_flag=True,
    help="Choose which matching sessions to delete from a checkbox list.",
)
@click.option("--dry-run", is_flag=True, help="List the matching sessions without deleting.")
@click.option("--yes", "-y", is_flag=True, help="Delete the matching sessions without asking.")
@click.option(
    "--server",
    default=None,
    help=(
        "Omnigent server URL. "
        "Defaults to the configured server, or a local server already running."
    ),
)
def session_delete(
    session_ids: tuple[str, ...],
    project: str | None,
    statuses: tuple[str, ...],
    older_than: str | None,
    title: str | None,
    include_archived: bool,
    delete_branch: bool,
    pick: bool,
    dry_run: bool,
    yes: bool,
    server: str | None,
) -> None:
    """Delete sessions you own, by id, by filter, or from a list.

    With SESSION_IDs, deletes those sessions. Otherwise lists your sessions
    that match every filter given, then asks before deleting them. With
    --pick, you tick the ones to delete from that list instead; --pick needs
    no filter. Deleting a session stops it and its sub-agents and removes its
    history and files.

    \b
    Examples:
      omnigent session delete conv_abc123 conv_def456
      omnigent session delete --status failed --older-than 7d
      omnigent session delete --project "Nightly runs" --status failed --yes
      omnigent session delete --older-than 30d --dry-run
      omnigent session delete --pick --status failed
    """
    has_filter = (
        project is not None
        or bool(statuses)
        or older_than is not None
        or bool(title)
        or include_archived
    )
    if session_ids and has_filter:
        raise click.UsageError("Pass session ids or filters, not both.")
    if session_ids and pick:
        raise click.UsageError("--pick chooses from a list, so it can't take session ids.")
    if pick and yes:
        raise click.UsageError("--pick asks which sessions to delete, so it can't take --yes.")
    if pick and not _can_show_picker():
        raise click.UsageError("--pick needs an interactive terminal.")
    if not session_ids and not has_filter and not pick:
        raise click.UsageError(
            "Pass session ids, --pick, or at least one of --project, --status, "
            "--older-than, --title or --include-archived."
        )
    older_than_s = _parse_age(older_than) if older_than is not None else None

    with _session_api_client(server) as client:
        if session_ids:
            if dry_run:
                click.echo("\n".join(f"Would delete {sid}" for sid in session_ids))
                return
            _delete_sessions(client, session_ids, delete_branch=delete_branch)
            return

        now = time.time()
        rows = _list_owned_sessions(
            client, project=project, title=title, include_archived=include_archived
        )
        selected = _select_sessions_to_delete(
            rows, statuses=statuses, older_than_s=older_than_s, now=now
        )
        if not selected:
            click.echo("No sessions match.")
            return
        if pick:
            picked = _pick_sessions_to_delete(selected, now)
            if not picked:
                click.echo("Nothing deleted.")
                return
            if dry_run:
                click.echo("\n".join(f"Would delete {sid}" for sid in picked))
                return
            _delete_sessions(client, picked, delete_branch=delete_branch)
            return
        click.echo(f"{len(selected)} session(s) match:")
        for row in selected:
            click.echo(_describe_session_row(row, now))
        if dry_run:
            return
        if not yes:
            click.confirm(f"Delete these {len(selected)} session(s)?", abort=True)
        _delete_sessions(client, [str(row["id"]) for row in selected], delete_branch=delete_branch)


# Shared option help for ``run`` and the harness commands. These are the same
# flags the legacy argparse CLI exposed — keeping them on the unified
# click CLI so users don't regress when a YAML declares no executor
# block (e.g. ``examples/hello_world.yaml``) or when they want to
# choose model/harness without editing the agent file. See
# ``omnigent.chat.run_chat`` for how local-agent options get baked
# into a materialized copy of the spec before the server starts.
_HARNESS_CHOICES_HELP = (
    "'claude' (alias for 'claude-sdk'), 'claude-sdk', 'codex', "
    "'cursor', 'kimi', "
    "'openai-agents', 'open-responses', 'pi', 'antigravity', 'qwen', 'goose', or 'copilot'"
)
_HARNESS_HELP = f"Harness to use for a local agent: {_HARNESS_CHOICES_HELP}."
_RUN_HARNESS_HELP = (
    f"Harness to use: {_HARNESS_CHOICES_HELP}. Without AGENT, launches that harness directly."
)
_FROM_OPENCLAW_HELP = (
    "Launch one agent from the OpenClaw/acpx registry without saving it to Omnigent config."
)
_MODEL_HELP = "Model to use for the agent."
_PROMPT_HELP = "Send this as the first message when the REPL starts."
_AGENT_HELP = (
    "Agent registered on the --server to start the session with. With -p and "
    "several registered agents, this picks the one to run."
)
_SYSTEM_PROMPT_HELP = "Instructions to use for the agent."
_RESUME_HELP = (
    "Resume a prior conversation. With no value, opens an interactive "
    "picker; with a conversation id (e.g. --resume conv_abc123), attaches "
    "directly to that conversation."
)
_CONTINUE_HELP = "Continue the most recent conversation for this agent."
_NO_SESSION_HELP = "Use a fresh temporary local session store for this run."


#: ``run --smart-routing`` is gone; the flag survives only to say where routing
#: moved. Remove the option (and the check that raises this) in 0.11.
def _run_smart_routing_removed() -> str:
    # Wrapper resolved at call time so the hint honors OMNIGENT_WRAPPER_COMMAND.
    return (
        "CLI smart routing is per-harness first-message only; use the web UI for "
        f"router-picked harnesses. Run `{cli_invocation()} claude --smart-routing` or "
        f"`{cli_invocation()} codex --smart-routing` to route this harness's first typed message."
    )


_FORK_HELP = "Fork an existing session by id and open the REPL on the fork."
_LOG_HELP = "Write a JSON dump of the conversation to ~/.omnigent/logs/ on exit."


_DEFAULT_HARNESS_PROMPTS = {
    "claude-sdk": (
        "You are Claude Code, running through Omnigent. "
        "Help the user with software engineering tasks."
    ),
    "codex": (
        "You are Codex, running through Omnigent. Help the user with software engineering tasks."
    ),
    "cursor": (
        "You are Cursor, running through Omnigent. Help the user with software engineering tasks."
    ),
    "kimi": (
        "You are Kimi Code, running through Omnigent. "
        "Help the user with software engineering tasks."
    ),
    "qwen": (
        "You are Qwen Code, running through Omnigent. "
        "Help the user with software engineering tasks."
    ),
    "goose": (
        "You are Goose, running through Omnigent. Help the user with software engineering tasks."
    ),
}
_DEFAULT_HARNESS_PROMPT = "You are a helpful coding agent running through Omnigent."

# Harnesses whose auto-generated launcher YAML should include an
# ``os_env`` block.  This triggers the workflow's ``ToolManager``
# to inject ``sys_os_*`` tools into the request so file/shell
# operations route through the Omnigent dispatch path (runner
# visibility, timeouts, error recovery) instead of the harness's
# internal built-in tools.
# Membership is tested on the canonical id, so "acp" covers every
# acp:<slug> launcher: without os_env the runner 404s the session's
# environment resource and the web UI unmounts the Files panel.
_OS_ENV_HARNESSES: frozenset[str] = frozenset(
    {"claude-sdk", "codex", "pi", "qwen", "goose", "kimi", "acp"}
)


def _validate_harness(harness: str) -> None:
    """
    Fail fast when *harness* is not a supported Omnigent harness.

    :param harness: Harness id from ``--harness``, e.g.
        ``"claude-sdk"``.
    :raises click.ClickException: If *harness* is unsupported.
    """
    from omnigent.spec._omnigent_compat import OMNIGENT_HARNESSES

    if canonicalize_harness(harness) in OMNIGENT_HARNESSES:
        return
    allowed = ", ".join(sorted(OMNIGENT_HARNESSES))
    raise click.ClickException(f"Unsupported harness {harness!r}. Expected one of: {allowed}.")


def _default_harness_prompt(harness: str) -> str:
    """
    Return the lightweight generated-agent instructions for *harness*.

    :param harness: Supported harness id.
    :returns: Prompt text for the generated Omnigent YAML.
    """
    return _DEFAULT_HARNESS_PROMPTS.get(harness, _DEFAULT_HARNESS_PROMPT)


def _resolve_openclaw_run_agent(identifier: str) -> AcpAgentEntry:
    """Resolve one OpenClaw/acpx agent for an ephemeral ``run`` launch."""
    from omnigent.onboarding.openclaw_config import (
        discover_openclaw_agents,
        openclaw_agents_to_acp_entries,
        resolve_openclaw_acp_agent,
    )

    discovery = discover_openclaw_agents()
    entry = resolve_openclaw_acp_agent(identifier, discovery=discovery)
    if entry is not None:
        return entry

    available = openclaw_agents_to_acp_entries(discovery.agents)
    hint = ", ".join(f"{entry.name} ({entry.slug})" for entry in available)
    detail = f" Available agents: {hint}." if hint else " No agents were discovered."
    if discovery.errors:
        paths = ", ".join(str(error.path) for error in discovery.errors)
        detail += f" Unreadable config: {paths}."
    raise click.ClickException(f"OpenClaw/acpx agent {identifier!r} was not found.{detail}")


def _materialize_harness_launcher_file(
    *,
    harness: str,
    model: str | None,
    system_prompt: str | None,
    acp_agent: AcpAgentEntry | None = None,
) -> Path:
    """
    Create a temporary standalone Omnigent YAML for no-AGENT ``run``.

    The generated file uses the single-file Omnigent YAML shape
    (``name`` / ``prompt`` / ``executor``), not native AP
    ``config.yaml``. Passing this file to ``run_chat`` exercises the
    same compat adapter as ``omnigent run examples/foo.yaml``.

    Harnesses listed in :data:`_OS_ENV_HARNESSES` get an ``os_env``
    block so the workflow injects ``sys_os_*`` tools into the
    request — routing file/shell operations through the Omnigent
    dispatch path rather than the harness's internal built-ins.

    :param harness: Supported harness id to launch, e.g.
        ``"claude-sdk"``.
    :param model: Optional model value to bake into ``executor``.
    :param system_prompt: Optional instructions text to use as the
        YAML's top-level ``prompt``.
    :param acp_agent: Optional one-shot ACP agent embedded in the temporary
        spec instead of resolved from global config.
    :returns: Path to the generated ``*.yaml`` file.
    :raises click.ClickException: If *harness* is unsupported.
    """
    _validate_harness(harness)
    canonical = canonicalize_harness(harness) or harness
    # An acp:<slug> harness id carries a colon: it canonicalizes to the base
    # `acp` harness, but the slug selects a user-configured ACP agent resolved
    # at spawn and must be preserved. So the effective harness id written to
    # executor.harness is the FULL acp:<slug> (keep the slug), or the canonical
    # id for every other harness (so aliases still resolve, e.g. kimi ->
    # kimi-code). The agent NAME and temp filename must be path-safe /
    # [a-zA-Z0-9_-]+, so the colon is sanitized there only.
    effective_harness = harness if canonical == "acp" and ":" in harness else canonical
    # Name preserves the user's input (matching the pre-acp behavior, e.g.
    # --harness claude -> name "claude"), sanitized for the colon so acp:<slug>
    # yields a valid [a-zA-Z0-9_-]+ name. Filename uses the canonical/effective
    # id (also colon-sanitized) as before.
    display_name = harness.replace(":", "-")

    tmpdir = Path(tempfile.mkdtemp(prefix="omnigent-harness-launcher-"))
    yaml_path = tmpdir / f"{effective_harness.replace(':', '-')}.yaml"

    executor: dict[str, object] = {"harness": effective_harness}
    if model is not None:
        executor["model"] = model
    if acp_agent is not None:
        if canonical != "acp":
            raise click.ClickException("An ephemeral ACP agent requires the acp harness.")
        # Embed all fields that affect spawn so the remote server sees the same
        # agent config as the client. Preserve session_id_mode, send_model,
        # omnigent_mcp, env_passthrough, and model.
        agent_dict: dict[str, object] = {
            "name": acp_agent.name,
            "command": acp_agent.command,
        }
        if acp_agent.model is not None:
            agent_dict["model"] = acp_agent.model
        if acp_agent.session_id_mode != "server":
            agent_dict["session_id_mode"] = acp_agent.session_id_mode
        if acp_agent.send_model:
            agent_dict["send_model"] = acp_agent.send_model
        if not acp_agent.omnigent_mcp:
            agent_dict["omnigent_mcp"] = acp_agent.omnigent_mcp
        if acp_agent.env_passthrough:
            agent_dict["env_passthrough"] = list(acp_agent.env_passthrough)
        executor["acp_agent"] = agent_dict

    raw = {
        "name": display_name,
        "prompt": system_prompt or _default_harness_prompt(canonical),
        "executor": executor,
    }
    if canonical in _OS_ENV_HARNESSES:
        raw["os_env"] = {"type": "caller_process", "sandbox": {"type": "none"}}
    yaml_path.write_text(yaml.safe_dump(raw, default_flow_style=False), encoding="utf-8")
    return yaml_path


def _missing_run_agent_message() -> str:
    """Return the no-AGENT ``run`` guidance shown on missing input."""
    return (
        "Provide an AGENT path, pass --server to connect to a server, "
        "or pass --harness to launch a built-in "
        "harness directly:\n"
        "  omnigent run examples/hello_world.yaml\n"
        "  omnigent run --server http://localhost:6767\n"
        "  omnigent run --harness claude-sdk\n"
        "  omnigent run --harness codex"
    )


@dataclass(frozen=True)
class _ResumeChoice:
    """
    Outcome of parsing the click ``--resume`` option value.

    Named fields rather than a tuple so a future shape change (e.g. a
    third resume mode) doesn't become a positional break at every
    call site.
    """

    picker: bool
    conversation_id: str | None


def _split_resume_value(resume: str | None) -> _ResumeChoice:
    """
    Translate the click ``--resume`` option value into the internal
    ``resume_picker`` / ``resume_conversation_id`` shape.

    ``--resume`` is wired with ``is_flag=False`` + ``flag_value``, so
    click hands us one of three values:

    - ``None`` — option absent. No resume requested.
    - :data:`_RESUME_PICKER_SENTINEL` — ``--resume`` passed without a
      value. User wants the interactive picker.
    - any other string — ``--resume <id>``. User wants to attach to
      that specific conversation id.

    The downstream dispatcher / ``run_chat`` boundary still takes the
    two-field shape (the picker mode and the conv-id mode end up in
    different code paths inside ``_resolve_resume_target``); the
    split lives here so the click layer is the only place that knows
    about the consolidation.
    """
    if resume is None:
        return _ResumeChoice(picker=False, conversation_id=None)
    if resume == _RESUME_PICKER_SENTINEL:
        return _ResumeChoice(picker=True, conversation_id=None)
    return _ResumeChoice(picker=False, conversation_id=resume)


# Params that are one-shot or replaced on resume — excluded from the
# resume command hint.  Everything else Click parsed is preserved
# automatically, so new flags don't need any resume-hint bookkeeping.
_RESUME_SKIP_PARAMS: frozenset[str] = frozenset(
    {
        "prompt",
        "resume",
        "resume_latest",
        "fork_session_id",
        # ephemeral is session-scoped infrastructure flag, not
        # meaningful across invocations.
        "ephemeral",
        # The resumed session already has its agent, and --agent is
        # rejected alongside --resume.
        "agent",
    }
)


def _build_resume_parts() -> list[str]:
    """Build the flag-preserving prefix for the resume command from Click's
    parsed context.

    Iterates the active Click context's parameters and reconstructs
    every flag/argument whose value differs from its default, skipping
    one-shot params (``-p``, ``--fork``, ``-c``, ``--resume``, etc.).
    The caller appends ``--resume <conversation_id>`` and joins with
    :func:`shlex.join`.

    Must be called while a Click context is active (i.e. inside a
    Click command handler or a function it calls synchronously).

    :returns: Argument list prefix, e.g.
        ``["omnigent", "run", "agent.yaml", "--server",
        "https://example.com"]``.
    """
    ctx = click.get_current_context()
    parts: list[str] = ctx.command_path.split()

    for param in ctx.command.params:
        if param.name is None or param.name in _RESUME_SKIP_PARAMS:
            continue
        value = ctx.params.get(param.name)
        if value is None or value == param.default:
            continue

        if isinstance(param, click.Argument):
            parts.append(str(value))
        elif isinstance(param, click.Option):
            # Prefer the long-form flag (e.g. --harness over -h).
            flag = max(param.opts, key=len)
            if param.is_flag:
                parts.append(flag)
            else:
                parts.append(flag)
                parts.append(str(value))

    return parts


@dataclass(frozen=True)
class _NativeTerminalDispatchSpec:
    module: str
    function: str
    args_param: str
    model_strategy: Literal["passthrough", "first_class", "explicit_passthrough"] = "passthrough"
    prompt_param: str | None = None


_NATIVE_TERMINAL_DISPATCH_SPECS: dict[str, _NativeTerminalDispatchSpec] = {
    "claude": _NativeTerminalDispatchSpec(
        module="omnigent.harnesses.claude_native.main",
        function="run_claude_native",
        args_param="extra_args",
        prompt_param="prompt",
    ),
    "codex": _NativeTerminalDispatchSpec(
        module="omnigent.harnesses.codex_native.main",
        function="run_codex_native",
        args_param="extra_args",
        model_strategy="first_class",
        prompt_param="prompt",
    ),
    "pi": _NativeTerminalDispatchSpec(
        module="omnigent.harnesses.pi_native.main",
        function="run_pi_native",
        args_param="extra_args",
    ),
    "opencode": _NativeTerminalDispatchSpec(
        module="omnigent.harnesses.opencode_native.main",
        function="run_opencode_native",
        args_param="extra_args",
        model_strategy="first_class",
    ),
    "cursor": _NativeTerminalDispatchSpec(
        module="omnigent.harnesses.cursor_native.main",
        function="run_cursor_native",
        args_param="extra_args",
    ),
    "kimi": _NativeTerminalDispatchSpec(
        module="omnigent.harnesses.kimi_native.main",
        function="run_kimi_native",
        args_param="extra_args",
    ),
    "devin": _NativeTerminalDispatchSpec(
        module="omnigent.harnesses.devin_native.main",
        function="run_devin_native",
        args_param="extra_args",
        model_strategy="first_class",
        prompt_param="prompt",
    ),
    "kiro": _NativeTerminalDispatchSpec(
        module="omnigent.harnesses.kiro_native.main",
        function="run_kiro_native",
        args_param="extra_args",
        model_strategy="first_class",
        prompt_param="prompt",
    ),
    "goose": _NativeTerminalDispatchSpec(
        module="omnigent.harnesses.goose_native.main",
        function="run_goose_native",
        args_param="extra_args",
        model_strategy="explicit_passthrough",
    ),
    "antigravity": _NativeTerminalDispatchSpec(
        module="omnigent.harnesses.antigravity_native.main",
        function="run_antigravity_native",
        args_param="extra_args",
        model_strategy="first_class",
    ),
    "qwen": _NativeTerminalDispatchSpec(
        module="omnigent.harnesses.qwen_native.main",
        function="run_qwen_native",
        args_param="extra_args",
        model_strategy="explicit_passthrough",
    ),
    "hermes": _NativeTerminalDispatchSpec(
        module="omnigent.harnesses.hermes_native.main",
        function="run_hermes_native",
        args_param="extra_args",
        model_strategy="explicit_passthrough",
    ),
}


def _dispatch_native_terminal_harness(
    *,
    harness: str,
    server: str | None,
    model: str | None,
    model_from_cli: bool,
    prompt: str | None,
    system_prompt: str | None,
    tools: str | None,
    log: bool,
    debug_events: bool,
    resume_conversation_id: str | None,
    resume_picker: bool,
    resume_latest: bool,
    fork_session_id: str | None,
    ephemeral: bool,
    auto_open_conversation: bool,
) -> bool:
    """
    Launch a ``*-native`` terminal harness via its TUI wrapper directly.

    ``run --harness cursor-native`` (and the claude/codex/pi equivalents)
    must NOT go through the materialized-launcher REPL: that drives an
    Omnigent turn per message — which persists its own user item — *while*
    the harness forwarder mirrors the same message back from the TUI's
    transcript, recording every user message twice. These harnesses are
    terminal-mirror sessions whose turns originate in the TUI, so dispatch
    straight to the native wrapper (the same code ``omnigent cursor`` /
    ``omnigent claude`` / etc. run), keeping the TUI the single source of
    turns. A top-level ``--model`` is forwarded in the shape each wrapper
    expects; wrappers with their own config receive it only when explicitly
    provided on the command line.

    ``--continue`` is honored (not rejected): it resolves to this harness's
    most-recent conversation and hands that off to the wrapper, matching the
    pre-dispatch launcher behavior so it is not a silent resume regression.

    :param harness: The requested ``--harness`` value (canonical or alias).
    :returns: ``True`` when *harness* is a native terminal harness and was
        dispatched here; ``False`` when it is not one (caller continues).
    """
    from omnigent.native.native_coding_agents import native_coding_agent_for_harness

    native_agent = native_coding_agent_for_harness(harness)
    if native_agent is None:
        return False
    spec = _NATIVE_TERMINAL_DISPATCH_SPECS.get(native_agent.key)
    if spec is None:  # pragma: no cover - new native agent added without a dispatch spec
        raise click.ClickException(f"No native terminal launcher wired for harness {harness!r}.")

    # The native TUI wrappers attach to a tmux pane and own their own turn
    # loop, so REPL-only options have no analog there. Reject them loudly
    # rather than silently dropping them, and point at the dedicated
    # subcommand. (``--continue``/``--resume <id>``/``--resume`` picker ARE
    # supported below — they map onto the wrapper's session selection.)
    unsupported = [
        flag
        for flag, active in (
            ("-p/--prompt", prompt is not None and spec.prompt_param is None),
            ("--system-prompt", system_prompt is not None),
            ("--tools", tools is not None),
            ("--log", log),
            ("--debug-events", debug_events),
            ("--fork", fork_session_id is not None),
            ("--no-session", ephemeral),
        )
        if active
    ]
    if unsupported:
        # These are REPL-only options with no analog in the TUI — and the
        # dedicated subcommand doesn't accept them either (it would treat them
        # as passthrough args), so tell the user to drop them rather than
        # redirect. ``--model`` and session selection (--resume/--continue) ARE
        # honored here.
        raise click.ClickException(
            f"`run --harness {harness}` launches the {native_agent.display_name} TUI directly; "
            f"the REPL-only option(s) {', '.join(unsupported)} have no effect there — remove them."
        )

    server = _ensure_backend(server)
    passthrough = ("--model", model) if model else ()

    # Resolve --continue to a concrete conversation id (the wrappers take a
    # session id / picker, not a "latest" flag). Precedence matches the REPL:
    # an explicit id wins, then the picker, then --continue.
    session_id = resume_conversation_id
    if session_id is None and not resume_picker and resume_latest:
        from omnigent.chat import _remote_headers, _resolve_latest_conversation_id

        session_id = _resolve_latest_conversation_id(
            base_url=server,
            agent_name=native_agent.agent_name,
            headers=_remote_headers(server_url=server, host_id=None),
        )
        # The user explicitly asked to continue; if there's nothing to continue,
        # fail loud rather than silently starting fresh (matches the REPL's
        # _resolve_resume_target behavior).
        if session_id is None:
            raise click.ClickException(
                f"No prior conversation for agent {native_agent.agent_name!r}."
            )

    common = {
        "server": server,
        "session_id": session_id,
        "resume_picker": resume_picker,
        "auto_open_conversation": auto_open_conversation,
    }
    launcher_kwargs: dict[str, object] = dict(common)
    if spec.model_strategy == "first_class":
        launcher_kwargs[spec.args_param] = ()
        launcher_kwargs["model"] = model
    elif spec.model_strategy == "explicit_passthrough":
        launcher_kwargs[spec.args_param] = passthrough if model_from_cli else ()
    else:
        launcher_kwargs[spec.args_param] = passthrough
    if spec.prompt_param is not None:
        launcher_kwargs[spec.prompt_param] = prompt

    launcher = getattr(import_module(spec.module), spec.function)
    launcher(**launcher_kwargs)
    return True


# ── Smart Routing (arm the session, the harness routes the first message) ─
# The CLI never routes a prompt at create time: ``--smart-routing`` turns Smart
# Routing on for a new session and the harness's own first-message hook picks
# the model once the user types. Routing a prompt up front is the web UI's job.


def _reject_smart_routing_prompt(prompt: str | None) -> None:
    """
    Reject ``--smart-routing`` combined with ``-p``.

    The CLI routes the first message typed *inside* the harness, so a prompt
    handed over up front would launch on an unrouted model with no sign that
    the request was dropped.

    :param prompt: The ``-p`` text, or ``None``.
    :returns: None when the combination is fine.
    :raises click.UsageError: When *prompt* carries text.
    """
    if prompt is None or not prompt.strip():
        return
    raise click.UsageError(
        "--smart-routing routes the first message you type in the harness, so it "
        "cannot be combined with -p/--prompt. Drop -p and type the prompt in the "
        "TUI, or start the session from the web UI to route a prompt at create time."
    )


def _reject_smart_routing_resume(*, resuming: bool, flag: str = "--resume") -> None:
    """
    Reject ``--smart-routing`` combined with a resume.

    Routing happens when the session is created, so a routed launch is always a
    new session; resuming one would silently ignore the routing request.

    :param resuming: ``True`` when the invocation targets an existing session.
    :param flag: The flag to name in the error, e.g. ``"--continue"``.
    :returns: None when the combination is fine.
    :raises click.ClickException: When *resuming* is ``True``.
    """
    if not resuming:
        return
    raise click.ClickException(
        f"--smart-routing routes a new session, so it cannot be combined with {flag}. "
        f"Drop {flag} to route, or drop --smart-routing to reopen the existing session "
        "on its own model."
    )


def _launch_project_name(
    _ctx: click.Context, _param: click.Parameter, value: str | None
) -> str | None:
    """
    Validate a native launch's ``--project`` value before any side effect.

    :param value: The raw option value, e.g. ``" factory workers "``.
    :returns: The trimmed name, or ``None`` when the option is absent.
    :raises click.BadParameter: When the name is blank or too long.
    """
    if value is None:
        return None
    from omnigent.tools.builtins.session_projects import MAX_PROJECT_NAME_LENGTH

    trimmed = value.strip()
    if not trimmed:
        raise click.BadParameter("the project name must not be empty")
    if len(trimmed) > MAX_PROJECT_NAME_LENGTH:
        raise click.BadParameter(
            f"the project name must be at most {MAX_PROJECT_NAME_LENGTH} characters"
        )
    return trimmed


def _reject_project_on_resume(project: str | None, *, resuming: bool) -> None:
    """
    Reject ``--project`` combined with a resume.

    :param project: The validated ``--project`` name, or ``None``.
    :param resuming: ``True`` when the invocation targets an existing session.
    :raises click.UsageError: When both are set.
    """
    if project is None or not resuming:
        return
    raise click.UsageError(
        "--project files a new session, so it cannot be combined with --resume. "
        "Drop --resume to start a new session in the project, or move the existing "
        "session from the web UI."
    )


# First release whose session create files into a project and accepts explicit
# null ``workspace``/``git``. Older servers reject that metadata or drop the project.
_PROJECT_AWARE_CREATE_MIN_SERVER = "0.22.0"


def _parsed_server_version(reported: object) -> Version | None:
    """
    Parse a server-reported version string.

    :param reported: The reported value, e.g. ``"0.22.0"``, ``"source"`` or ``None``.
    :returns: The parsed version, or ``None`` when it isn't a valid version string.
    """
    from packaging.version import Version

    if not isinstance(reported, str):
        return None
    try:
        return Version(reported)
    # ``InvalidVersion`` is a ``ValueError``; an oversized number raises a plain one.
    except ValueError:
        return None


async def _server_info_version(client: httpx.AsyncClient) -> tuple[object, Version | None]:
    """
    Read ``server_version`` from ``GET /v1/info``, best effort.

    :param client: Authenticated client pointed at the Omnigent server.
    :returns: The reported value and its parsed version; ``(None, None)`` when
        the request fails or the field is missing, and a ``None`` version when
        the value isn't a valid version string.
    """
    import httpx

    from omnigent.util.http_retry import wait_out_rate_limits

    try:
        resp = await wait_out_rate_limits(lambda: client.get("/v1/info"))
        resp.raise_for_status()
        payload = resp.json()
    except (httpx.HTTPError, ValueError):
        return None, None
    reported = payload.get("server_version") if isinstance(payload, dict) else None
    return reported, _parsed_server_version(reported)


async def _require_project_aware_session_create(client: httpx.AsyncClient) -> None:
    """
    Refuse ``--project`` before any write when the server can't file new sessions.

    :param client: Authenticated client pointed at the Omnigent server.
    :raises click.ClickException: When the server is older than
        :data:`_PROJECT_AWARE_CREATE_MIN_SERVER` or reports no usable version.
    :raises httpx.HTTPError: When the version can't be fetched.
    """
    from packaging.version import Version

    # Managed servers answer ``/api/version`` with ``"source"`` but report the
    # real version in ``/v1/info``; ``/api/version`` covers servers without it.
    reported, server_version = await _server_info_version(client)
    if server_version is None:
        resp = await client.get("/api/version")
        resp.raise_for_status()
        payload = resp.json()
        reported = payload.get("version") if isinstance(payload, dict) else None
        server_version = _parsed_server_version(reported)
    if server_version is None:
        raise click.ClickException(
            "--project needs an Omnigent server that reports its version; "
            f"this server reported {reported!r}."
        )
    if server_version < Version(_PROJECT_AWARE_CREATE_MIN_SERVER):
        raise click.ClickException(
            f"This Omnigent server ({reported}) can't file new sessions in a project. "
            f"--project needs server {_PROJECT_AWARE_CREATE_MIN_SERVER} or later; "
            "upgrade the server or launch without --project."
        )


def _resolve_launch_project_id(*, server: str, project_name: str) -> str:
    """
    Return the id of the caller's project named *project_name*, creating it if missing.

    Resolved before the session exists, so a failure leaves no session behind.

    :param server: Resolved Omnigent server base URL, e.g. ``"http://127.0.0.1:8123"``.
    :param project_name: A validated project name, e.g. ``"factory workers"``.
    :returns: The project id.
    :raises click.ClickException: When the project can't be listed or created.
    """
    import asyncio

    import httpx

    from omnigent.chat import _remote_headers
    from omnigent.cli_auth import open_server_client
    from omnigent.runner.session_projects import resolve_project_id

    async def resolve() -> tuple[str, bool]:
        headers = _remote_headers(server_url=server, host_id=None)
        async with open_server_client(server, headers=headers) as client:
            await _require_project_aware_session_create(client)
            return await resolve_project_id(client, project_name)

    try:
        project_id, created = asyncio.run(resolve())
    except (httpx.HTTPError, ValueError) as exc:
        raise click.ClickException(
            f"Could not use project {project_name!r}: {type(exc).__name__}: {exc}"
        ) from exc
    if created:
        click.echo(f"omnigent: created project {project_name!r}.", err=True)
    return project_id


def _smart_routing_preflight(*, server: str, harness: str) -> str | None:
    """
    Check that Smart Routing can serve *harness* here, before any launch writes.

    :param server: Resolved Omnigent server base URL.
    :param harness: Canonical native harness to bind, e.g. ``"codex-native"``.
    :returns: The host id the armed session should bind, or ``None`` when the
        server doesn't know this host yet.
    :raises click.ClickException: When Smart Routing is unavailable.
    """
    from omnigent.smart_routing_cli import check_smart_routing_available, known_host_id

    # The session must be bound to the host it will run on: the server builds
    # the router's candidate model catalog from that host's model-options
    # frames, so the daemon has to be connected before we create (the wrapper
    # ensures it again on attach; the call is idempotent).
    host_id: str | None
    try:
        from omnigent.host.identity import load_or_create_host_identity

        _ensure_host_daemon(server)
        host_id = known_host_id(base_url=server, host_id=load_or_create_host_identity().host_id)
    except (OSError, ValueError):
        # No host identity yet — the per-host gate has nothing to read, which
        # is the same "unknown does not gate" case as an older host.
        host_id = None
    check_smart_routing_available(
        base_url=server,
        harnesses=(harness,),
        host_id=host_id,
    )
    return host_id


def _smart_routing_decision(
    *, server: str, harness: str, host_id: str | None, project_id: str | None = None
) -> ArmedSession:
    """
    Create the session Smart Routing will route in, after :func:`_smart_routing_preflight`.

    A create the server rejects comes back as a result with no session whose
    notice is printed here, so the caller only has to launch a plain wrapper
    session.

    Nothing is routed at create: the session carries Smart Routing on, and
    *harness*'s own first-message hook picks the model once the user types,
    which is what the stderr line reports.

    :param server: Resolved Omnigent server base URL.
    :param harness: Canonical native harness to bind, e.g. ``"codex-native"``.
    :param host_id: Host id returned by the preflight, or ``None`` for a hostless create.
    :param project_id: Project to file the armed session in, e.g. ``"proj_abc123"``.
    :returns: The armed session to attach the wrapper to.
    """
    from omnigent.smart_routing_cli import arm_smart_routing_session

    armed = arm_smart_routing_session(
        base_url=server,
        harness=harness,
        host_id=host_id,
        # The server requires a workspace with a host_id, and this is the cwd
        # the wrapper will attach in.
        workspace=str(Path.cwd().resolve()) if host_id is not None else None,
        project_id=project_id,
    )
    click.echo(
        armed.notice
        or "omnigent: Smart Routing is on for this session; your first message picks the model.",
        err=True,
    )
    return armed


def _reject_agent_with_native_terminal_harness(harness: str) -> None:
    """
    Reject ``run AGENT --harness <x>-native``: native harnesses own their TUI.

    A ``*-native`` harness mirrors an external CLI's own TUI; the agent spec's
    prompt/tools are never consulted, and driving it through the REPL would
    double-record every message (Omnigent turn + forwarder mirror). So an
    explicit AGENT path combined with a native terminal harness has no coherent
    meaning — fail loud and point at the dedicated subcommand.

    :param harness: The requested ``--harness`` value (canonical or alias).
    :raises click.ClickException: When *harness* is a native terminal harness.
    """
    from omnigent.native.native_coding_agents import native_coding_agent_for_harness

    native_agent = native_coding_agent_for_harness(harness)
    if native_agent is None:
        return
    raise click.ClickException(
        f"`--harness {harness}` launches the {native_agent.display_name} TUI and "
        f"ignores an AGENT spec; drop the AGENT path and run "
        f"`omnigent {native_agent.terminal_name}` (or `run --harness {harness}`)."
    )


def _dispatch_run(
    *,
    target: str | None,
    tools: str | None,
    harness: str | None,
    model: str | None,
    prompt: str | None,
    system_prompt: str | None,
    server: str | None = None,
    resume_picker: bool = False,
    resume_latest: bool = False,
    resume_conversation_id: str | None = None,
    fork_session_id: str | None = None,
    ephemeral: bool = False,
    log: bool = False,
    debug_events: bool = False,
    resume_parts: list[str] | None = None,
    auto_open_conversation: bool = False,
    server_from_cli: bool = False,
    model_from_cli: bool = False,
    acp_agent: AcpAgentEntry | None = None,
    agent: str | None = None,
) -> None:
    """
    Route ``omnigent run`` to the right impl.

    The click path always drives the Omnigent server-backed REPL. With
    ``--server <url>``, use that server URL instead of starting a
    local server. (``omnigent attach`` is a separate attach-only
    client and does NOT route through here.)

    :param target: Agent YAML/directory path, or ``None`` for
        ``run --harness ...`` launcher mode / ``--server`` direct-server
        mode.
    :param tools: ``--tools`` client-side tool set name.
    :param harness: ``--harness`` value.
    :param model: ``--model`` value.
    :param prompt: ``-p`` / ``--prompt`` value.
    :param system_prompt: ``--system-prompt`` value.
    :param server: Server URL from ``--server`` or config. With a local
        target, this is the Omnigent server used for upload/session setup; with
        no target and explicit ``--server``, this is the direct server.
    :param resume_picker: True when ``--resume`` / ``-r`` is set with
        no value (interactive picker).
    :param resume_latest: True when ``--continue`` / ``-c`` is set.
    :param resume_conversation_id: Explicit conversation id from
        ``--resume <id>``.
    :param fork_session_id: When set, fork this session and open the
        REPL on the fork. Mutually exclusive with ``--resume`` and
        ``--continue``.
    :param ephemeral: True when ``--no-session`` is set.
    :param log: True when ``--log`` is set.
    :param debug_events: True when ``--debug-events`` is set.
        Enables the SSE event tape overlay, JSONL event logging,
        and pipeline counters in the toolbar.
    :param resume_parts: Pre-built argument list prefix for the
        resume command shown on exit, e.g.
        ``["omnigent", "run", "agent.yaml", "--harness", "codex"]``.
        ``None`` when called outside the Click command path.
    :param auto_open_conversation: When ``True``, open the
        browser conversation URL when the session id becomes known.
    :param server_from_cli: ``True`` when ``--server`` was explicitly
        provided on the command line. Used to distinguish direct-server
        mode from a configured default server.
    :param model_from_cli: ``True`` when ``--model`` was explicitly provided
        on the command line rather than loaded from config.
    :param acp_agent: Optional one-shot ACP agent carried in the generated
        temporary spec instead of loaded from global config.
    :param agent: ``--agent`` value: the registered agent a direct ``--server``
        session starts with, e.g. ``"scribe"``. ``None`` discovers one.
    """
    if target is not None and _is_server_url(target):
        raise click.ClickException(
            "Server URLs are no longer accepted as the AGENT argument. "
            f"Use `{cli_invocation()} run --server {target}` instead."
        )

    if fork_session_id is not None:
        if resume_conversation_id or resume_latest or resume_picker:
            raise click.ClickException(
                "--fork is mutually exclusive with --resume and --continue."
            )
        if prompt is not None:
            raise click.ClickException(
                "--fork requires interactive REPL mode; remove -p/--prompt."
            )

    if target is None:
        # Truthiness, not ``is not None``: an empty ``--server ""`` selects local
        # mode (see ``_ensure_backend``), so it must not be treated as a direct
        # server URL and normalized into the bare scheme ``"https:"``.
        if server_from_cli and server and harness is None:
            # Normalize like every other entry point: expand a bare workspace
            # URL to its /api/2.0/omnigent mount and strip any ?o= query. Else
            # a direct ``--server`` request hits the root and bounces to /login.
            base_url = _resolve_server_url(server).api_base
            # Direct ``--server`` (no AGENT) has no local runner to bind, so an
            # interactive resume-by-id is an ATTACH: route it through the
            # `attach` pair (`_require_live_conversation` + `run_attach`), not
            # the picker+create path that crashed at runner-bind ("requires a
            # registered runner id"). Only the *pure interactive*
            # shape reroutes — a one-shot ``-p`` or any local-agent-only flag
            # (--model/--system-prompt/--log/--no-session) falls through to the
            # existing remote-URL path below, which one-shots or fails loud as
            # before instead of silently no-op'ing here. Picker/`--continue`
            # have no id to attach to and likewise stay on that path.
            # Pure interactive shape = no one-shot prompt and no local-agent-only
            # override; the ``resume_conversation_id is not None`` check stays in
            # the ``if`` so the type narrows for the calls below.
            is_interactive_shape = (
                prompt is None
                and not resume_latest
                and not resume_picker
                and fork_session_id is None
                and not log
                and not ephemeral
                and model is None
                and system_prompt is None
            )
            if resume_conversation_id is not None and is_interactive_shape:
                from omnigent.chat import _redirect_native_resume_if_needed, run_attach

                if _redirect_native_resume_if_needed(
                    base_url=base_url,
                    conversation_id=resume_conversation_id,
                    auto_open_conversation=auto_open_conversation,
                ):
                    return

                _require_live_conversation(
                    base_url=base_url,
                    conversation_id=resume_conversation_id,
                )
                run_attach(
                    base_url=base_url,
                    conversation_id=resume_conversation_id,
                    client_tools=tools,
                    debug_events=debug_events,
                    auto_open_conversation=auto_open_conversation,
                    # Keep the run-style parts so the exit "Resume:" hint
                    # reproduces the (now-working) command the user ran.
                    resume_parts=resume_parts,
                )
                return

            from omnigent.chat import run_chat

            run_chat(
                target=base_url,
                client_tools=tools,
                server_url=None,
                harness=harness,
                model=model,
                prompt=prompt,
                system_prompt=system_prompt,
                ephemeral=ephemeral,
                resume_conversation_id=resume_conversation_id,
                resume_latest=resume_latest,
                resume_picker=resume_picker,
                fork_session_id=fork_session_id,
                log=log,
                debug_events=debug_events,
                resume_parts=resume_parts,
                auto_open_conversation=auto_open_conversation,
                agent_name=agent,
            )
            return
        if harness is None:
            raise click.ClickException(_missing_run_agent_message())
        # ``*-native`` terminal harnesses launch their own TUI wrapper instead of
        # the materialized-launcher REPL — the REPL would double-record every
        # user message (Omnigent turn + forwarder mirror). Returns False for
        # non-native harnesses, which fall through to the launcher below.
        if _dispatch_native_terminal_harness(
            harness=harness,
            server=server,
            model=model,
            model_from_cli=model_from_cli,
            prompt=prompt,
            system_prompt=system_prompt,
            tools=tools,
            log=log,
            debug_events=debug_events,
            resume_conversation_id=resume_conversation_id,
            resume_picker=resume_picker,
            resume_latest=resume_latest,
            fork_session_id=fork_session_id,
            ephemeral=ephemeral,
            auto_open_conversation=auto_open_conversation,
        ):
            return
        if ephemeral:
            raise click.ClickException(
                "--no-session requires an AGENT path; no-AGENT harness launch "
                "already uses a generated temporary agent spec."
            )
        target = str(
            _materialize_harness_launcher_file(
                harness=harness,
                model=model,
                system_prompt=system_prompt,
                acp_agent=acp_agent,
            )
        )
        harness = None
        model = None
        system_prompt = None
    elif harness is not None:
        _validate_harness(harness)
        # A ``*-native`` harness IS its own TUI agent — pairing it with an AGENT
        # spec is meaningless, and routing it through the REPL would double-record
        # every message (Omnigent turn + forwarder mirror, same as the no-AGENT
        # path above). Reject rather than silently launch the broken surface.
        _reject_agent_with_native_terminal_harness(harness)

    if server is not None:
        if _is_server_url(target):
            raise click.ClickException(
                "--server is for binding a LOCAL agent YAML to a remote "
                "server. Pass a YAML path as the target (got a URL)."
            )

    harness = canonicalize_harness(harness)
    if prompt is not None:
        if resume_conversation_id is not None or resume_latest or resume_picker:
            from omnigent.chat import run_chat

            run_chat(
                target=target,
                client_tools=tools,
                server_url=server,
                harness=harness,
                model=model,
                prompt=prompt,
                system_prompt=system_prompt,
                ephemeral=ephemeral,
                resume_conversation_id=resume_conversation_id,
                resume_latest=resume_latest,
                resume_picker=resume_picker,
                debug_events=debug_events,
                auto_open_conversation=auto_open_conversation,
            )
            return
        if log:
            raise click.ClickException(
                "--log is only supported in interactive REPL mode on this CLI path; "
                "remove -p/--prompt to run headlessly."
            )
        # Headless ``-p`` runs against the daemon-backed server too (the
        # host daemon connects to ``--server`` or starts a local server),
        # so it stays consistent with interactive mode. ``run_chat`` runs
        # one-shot and exits when ``initial_message`` is set. The only
        # exception is ``--no-session``: it keeps the legacy in-process
        # ephemeral path via ``run_prompt`` (no daemon, no persistence).
        if not ephemeral:
            from omnigent.chat import run_chat

            run_chat(
                target=target,
                client_tools=tools,
                server_url=server,
                harness=harness,
                model=model,
                prompt=prompt,
                system_prompt=system_prompt,
                ephemeral=False,
                debug_events=debug_events,
                auto_open_conversation=auto_open_conversation,
            )
            return

        from omnigent.chat import run_prompt

        run_prompt(
            target=target,
            client_tools=tools,
            harness=harness,
            model=model,
            prompt=prompt,
            system_prompt=system_prompt,
            ephemeral=ephemeral,
        )
        return

    from omnigent.chat import run_chat

    run_chat(
        target=target,
        client_tools=tools,
        server_url=server,
        harness=harness,
        model=model,
        prompt=None,
        system_prompt=system_prompt,
        ephemeral=ephemeral,
        resume_conversation_id=resume_conversation_id,
        resume_latest=resume_latest,
        resume_picker=resume_picker,
        fork_session_id=fork_session_id,
        log=log,
        debug_events=debug_events,
        resume_parts=resume_parts,
        auto_open_conversation=auto_open_conversation,
    )


def _resolve_attach_server(server: str | None, configured_server: str | None) -> str | None:
    """
    Resolve the Omnigent server URL ``attach`` should join.

    Resolution order: an explicit ``--server`` value, then the configured
    ``server`` default, then a local Omnigent server already running in the
    background. ``attach`` never starts a server, so this returns ``None``
    when none of those is available and the caller fails loud.

    :param server: Explicit ``--server`` value, e.g.
        ``"https://example.databricksapps.com"``, or ``None``.
    :param configured_server: The ``server`` default from config (the
        ``server`` key of the effective merged config), or ``None``.
    :returns: Normalized base URL without a trailing slash, or ``None``.
    """
    resolved = _resolve_attach_server_url(server, configured_server)
    return resolved.api_base if resolved is not None else None


def _resolve_attach_server_url(
    server: str | None, configured_server: str | None
) -> ServerUrl | None:
    """Resolve an attach target without discarding its workspace selector.

    :param server: Explicit ``--server`` value, or ``None``.
    :param configured_server: Configured server fallback, or ``None``.
    :returns: The resolved server value, including a SPOG workspace selector,
        or ``None`` when no remote or running local server is available.
    """
    chosen = server if server is not None else configured_server
    if chosen:
        return _resolve_server_url(chosen)
    local = local_server_url_if_healthy()
    return ServerUrl(local) if local else None


def _require_live_conversation(
    *,
    base_url: str,
    conversation_id: str,
) -> None:
    """
    Fail loud unless *conversation_id* is reachable on *base_url*.

    ``attach`` is an attach-only client; if the session is not live there
    is nothing to join, so we surface a clear error rather than letting the
    REPL connect to a phantom conversation. Issues a
    ``GET /v1/sessions/{id}``, waiting out a 429, and raises on a transport
    failure or any other non-200 status.

    :param base_url: Omnigent server base URL, e.g. ``"http://127.0.0.1:6767"``.
    :param conversation_id: Conversation id to attach to, e.g.
        ``"conv_abc123"``.
    :raises click.ClickException: When the server is unreachable or the
        conversation does not exist.
    :raises ServerRejectionError: If the server still rate limits the lookup once
        the retry budget is spent, or the user is banned.
    """
    result = _host_http_json(
        base_url=base_url,
        method="GET",
        path=f"/v1/sessions/{conversation_id}",
        wait_out_rate_limits=True,
    )
    # ``_host_http_json`` reports transport failures as status 0 (never
    # raises), so the server-down and missing-session cases both land here.
    from omnigent.util.server_url import display_server_url

    if result.status_code == 0:
        from omnigent.cli_diagnostics import SUPPRESS_RECOVERY_HINT_ATTR

        unreachable = click.ClickException(
            f"Couldn't reach a server at {display_server_url(base_url)}: "
            f"{_host_error_text(result.body)}. "
            "`attach` never starts a server — check the URL, or start one with "
            f"`{cli_invocation()} run`."
        )
        # No server answered, so this is no runner tunnel rejection: stale hosts aren't the cause.
        setattr(unreachable, SUPPRESS_RECOVERY_HINT_ATTR, True)
        raise unreachable
    from omnigent.server_rejection import (
        TRANSIENT_STATUS_CODES,
        ServerRejectionError,
        server_unavailable,
    )

    if result.rejection is not None:
        raise ServerRejectionError(result.rejection)
    if result.status_code in TRANSIENT_STATUS_CODES:
        # The server or its gateway can't answer right now; that says nothing about the session.
        raise ServerRejectionError(server_unavailable(result.status_code))
    if result.status_code != 200:
        raise click.ClickException(
            f"No live session '{conversation_id}' on {display_server_url(base_url)} "
            f"(server returned {result.status_code}). Run `{cli_invocation()} host status` "
            f"to list live sessions, or `{cli_invocation()} run <agent.yaml>` to start one."
        )


@cli.command()
@click.argument("conversation", required=False, metavar="[CONVERSATION_ID]")
@click.option(
    "--server",
    default=None,
    help=(
        "AP server hosting the session. Defaults to the configured server, "
        "or a local server already running in the background."
    ),
)
@click.option(
    "--tools",
    default=None,
    help="Client-side tool set name (e.g. 'coding') for shell access.",
)
@click.option(
    "--debug-events",
    "debug_events",
    is_flag=True,
    default=False,
    help=(
        "Enable the SSE-to-UI debug pipeline: Ctrl+E event tape "
        "overlay, JSONL event log (~/.omnigent/debug/), and "
        "pipeline stage counters in the toolbar."
    ),
)
def attach(
    conversation: str | None,
    server: str | None,
    tools: str | None,
    debug_events: bool,
) -> None:
    """Attach the REPL to a live session.

    ``attach`` is a thin client: it joins an already-running conversation
    on a server and streams its I/O. It never spawns a server, runner, or
    harness, applies no model/harness defaults, and errors loudly when
    there is nothing live to attach to. To START a session use
    ``omnigent run``; to reopen/restart a stored one use
    ``omnigent resume``.

    \b
    Examples:
      omnigent attach conv_abc123
      omnigent attach conv_abc123 --server https://<app>.databricksapps.com
    """
    cfg = _load_effective_config()
    base_url = _resolve_attach_server(server, cfg.get("server"))
    if base_url is None:
        raise click.ClickException(
            "No server to attach to. `attach` joins a LIVE session on a running "
            f"server — start one with `{cli_invocation()} run`, or point at one with "
            "`--server <url>`."
        )
    if conversation is None:
        from omnigent.util.server_url import display_server_url

        server_display = display_server_url(base_url)
        raise click.ClickException(
            "Nothing to attach to: `attach` joins a LIVE session by id. "
            f"Run `{cli_invocation()} host status` to list sessions on {server_display}, or "
            f"`{cli_invocation()} run <agent.yaml>` to start a new one."
        )
    _require_live_conversation(base_url=base_url, conversation_id=conversation)
    auto_open_conversation = _resolve_auto_open_conversation_from_config(cfg)
    from omnigent.chat import run_attach

    # Attach is a pure client: it joins the live session and dispatches turns to
    # the runner the host already bound (like the web UI co-drive), never
    # spawning a server/runner/harness. ``run_attach`` fails loud if the host
    # is offline (no online runner to dispatch to).
    run_attach(
        base_url=base_url,
        conversation_id=conversation,
        client_tools=tools,
        debug_events=debug_events,
        auto_open_conversation=auto_open_conversation,
        resume_parts=["cli", "attach", conversation, "--server", base_url],
    )


# `run` absorbs the legacy ``omnigent run`` subcommand. With an AGENT
# argument it opens the interactive REPL on a freshly started session;
# without AGENT it can launch a built-in harness directly via ``--harness``.
# Both paths route through the same Omnigent server+REPL dispatcher.
@cli.command()
@click.argument("target", required=False, metavar="[AGENT]")
@click.option(
    "--tools",
    default=None,
    help="Client-side tool set name (e.g. 'coding') for shell access.",
)
@click.option("--harness", default=None, help=_RUN_HARNESS_HELP)
@click.option(
    "--smart-routing",
    "smart_routing",
    is_flag=True,
    default=False,
    hidden=True,
    help=f"[REMOVED] Use `{cli_invocation()} claude|codex --smart-routing` or the web UI.",
)
@click.option(
    "--from-openclaw",
    "from_openclaw",
    default=None,
    metavar="AGENT",
    help=_FROM_OPENCLAW_HELP,
)
@click.option("--model", default=None, help=_MODEL_HELP)
@click.option("-p", "--prompt", default=None, help=_PROMPT_HELP)
@click.option("--system-prompt", "system_prompt", default=None, help=_SYSTEM_PROMPT_HELP)
@click.option(
    "-r",
    "--resume",
    "resume",
    is_flag=False,
    flag_value=_RESUME_PICKER_SENTINEL,
    default=None,
    help=_RESUME_HELP,
)
@click.option(
    "-c", "--continue", "resume_latest", is_flag=True, default=False, help=_CONTINUE_HELP
)
@click.option("--fork", "fork_session_id", default=None, help=_FORK_HELP)
@click.option("--no-session", "ephemeral", is_flag=True, default=False, help=_NO_SESSION_HELP)
@click.option("--log/--no-log", "log", default=False, help=_LOG_HELP)
@click.option(
    "--server",
    default=None,
    help=(
        "Remote omnigent URL. Uploads the local YAML as an ephemeral "
        "agent, spawns a LOCAL runner that tunnels to this server (so "
        "terminals/MCPs run on your laptop), and connects the REPL to it. "
        "Pass --server local to auto-spawn a persistent local server in the "
        "background and target that instead of a remote one, overriding any "
        'configured server default (--server "" does the same).'
    ),
)
@click.option("--agent", "agent", default=None, metavar="NAME", help=_AGENT_HELP)
@click.option(
    "--profile",
    "databricks_profile",
    default=None,
    metavar="NAME",
    help=(
        "Databricks config profile (~/.databrickscfg) to authenticate a "
        "remote --server with. Sets DATABRICKS_CONFIG_PROFILE so the SDK "
        "credential chain (service-principal M2M, PAT, OAuth) resolves that "
        "profile. Use for headless service-principal access to a Databricks "
        f"App without a prior `{cli_invocation()} login`."
    ),
)
@click.option(
    "--debug-events",
    "debug_events",
    is_flag=True,
    default=False,
    help=(
        "Enable the SSE-to-UI debug pipeline: Ctrl+E event tape "
        "overlay, JSONL event log (~/.omnigent/debug/), and "
        "pipeline stage counters in the toolbar."
    ),
)
@click.option(
    "--host",
    "register_host",
    is_flag=True,
    default=False,
    help=(
        "Register this machine as a host with the remote server "
        f"(inline equivalent of `{cli_invocation()} host`). Requires --server."
    ),
)
def run(
    target: str | None,
    tools: str | None,
    harness: str | None,
    smart_routing: bool,
    from_openclaw: str | None,
    model: str | None,
    prompt: str | None,
    system_prompt: str | None,
    resume: str | None,
    resume_latest: bool,
    fork_session_id: str | None,
    ephemeral: bool,
    log: bool,
    server: str | None,
    agent: str | None,
    databricks_profile: str | None,
    debug_events: bool,
    register_host: bool,
) -> None:
    """Start a session with an Omnigent agent.

    AGENT may be an agent YAML file or an agent directory. Without AGENT,
    pass ``--server`` to connect directly to a server, or pass
    ``--harness`` to launch a built-in harness directly.

    Default: omnigent server+REPL architecture (spawns a local
    server, REPL connects as an HTTP client). With ``--server <url>`` and
    no AGENT, connect directly to that server; with AGENT, use local
    runner + remote server topology (RUNNER.md §6 Flow 1) - laptop hosts
    runner/harnesses, server hosts state.

    \b
    Examples:
      omnigent run --harness claude-sdk
      omnigent run --harness codex -p "review the last commit"
      omnigent run --from-openclaw "Gemini CLI" -p "review the last commit"
      omnigent run examples/hello_world.yaml
      omnigent run examples/hello_world.yaml --harness codex --model gpt-5.4-mini
      omnigent run --server http://localhost:6767
      omnigent run --server http://localhost:6767 --agent scribe -p "hi"
      omnigent run --server local  # local server, ignoring any configured default
      omnigent run examples/databricks_coding_agent.yaml --server https://<app>.databricksapps.com
      omnigent run --server https://<app>.databricksapps.com --profile my-sp -p "hi"
    """
    # A remote --server authenticated via a named Databricks profile: point the
    # SDK credential chain (used by every remote-auth path in this process) at
    # that profile. Explicit here so the profile resolves without a prior
    # `omnigent login` — the headless service-principal path. Only mutates this
    # CLI process's env, not the shell. An explicit --profile wins over any
    # ambient DATABRICKS_CONFIG_PROFILE.
    if databricks_profile:
        os.environ["DATABRICKS_CONFIG_PROFILE"] = databricks_profile
    # `run` is a one-shot dispatch on the invoking client's behalf: bless the
    # ambient TRACEPARENT as this dispatch's caller trace context so the
    # spawned server/runner/harness spans join the caller's trace. Only this
    # deliberate capture propagates it — a long-lived server that merely
    # inherited a wrapper's TRACEPARENT does not extract it. On the
    # daemon-backed path the capture is inert: _build_host_daemon_env scrubs
    # the dispatch vars, so those runs keep response-derived traces.
    from omnigent.runtime.telemetry import capture_dispatch_trace_context

    capture_dispatch_trace_context()
    # Rejected before anything is resolved: `run` never routed in-harness, and
    # its create-time route is gone.
    if smart_routing:
        raise click.ClickException(_run_smart_routing_removed())
    # Apply config defaults for any value the user did not pass explicitly.
    # Explicit CLI args always take precedence; project defaults override
    # user defaults except for user-owned harness launch settings.
    server_source = click.get_current_context().get_parameter_source("server")
    server_from_cli = server_source is not None and server_source.name == "COMMANDLINE"
    # ``--server local`` (or ``--server ""``) is the documented "ignore any
    # configured remote and target a local server" request. Collapse it to the
    # ``None`` local-mode sentinel every downstream consumer already understands,
    # and remember that it was explicit so the config fallback below cannot put
    # the remote back. Without this, the value flowed on as a real server and
    # normalized to a bogus URL — ``""`` became the bare scheme ``"https:"``,
    # which then landed in the AGENT slot as "Agent path not found: https:".
    local_server_requested = server_from_cli and _is_local_server_request(server)
    if local_server_requested:
        server = None
        server_from_cli = False
    model_source = click.get_current_context().get_parameter_source("model")
    model_from_cli = model_source is click.core.ParameterSource.COMMANDLINE
    harness_source = click.get_current_context().get_parameter_source("harness")
    harness_from_cli = harness_source is not None and harness_source.name == "COMMANDLINE"

    acp_agent: AcpAgentEntry | None = None
    if from_openclaw is not None:
        if target is not None:
            raise click.ClickException("--from-openclaw cannot be combined with an AGENT path.")
        if harness_from_cli:
            raise click.ClickException("--from-openclaw cannot be combined with --harness.")
        acp_agent = _resolve_openclaw_run_agent(from_openclaw)
        harness = f"acp:{acp_agent.slug}"
    # Client-side harness resolution for acp:<slug>: resolve the slug before
    # embedding in the spec so it works with remote servers. The server would resolve
    # the slug from ITS config (if present), but fails when the agent is only
    # configured locally on the client. Embedding the resolved agent avoids this gap.
    # Preserve the existing config-lookup path as fallback; specs authored by hand
    # still use it.
    if acp_agent is None and harness is not None and harness.startswith("acp:"):
        from omnigent.onboarding.acp_auth import resolve_acp_agent

        slug = harness.split(":", 1)[1]
        acp_agent = resolve_acp_agent(slug)
    direct_server_cli = (
        target is None
        and server_from_cli
        and bool(server)
        and not harness_from_cli
        and acp_agent is None
    )
    if agent is not None:
        agent = agent.strip()
        if not agent:
            raise click.ClickException("--agent requires a non-empty agent name.")
        if not direct_server_cli:
            raise click.ClickException(
                "--agent names an agent registered on a server. Use it with "
                "`--server <url>` and no AGENT path or --harness."
            )
        if resume is not None or resume_latest or fork_session_id is not None:
            raise click.ClickException(
                "--agent starts a new session; it cannot be combined with "
                "--resume, --continue, or --fork."
            )

    _global_cfg = _load_effective_config()
    if target is None and not direct_server_cli and acp_agent is None:
        # Harness-aware default-agent resolution (this branch) under main's
        # direct-`--server` guard: skip the configured default_agent when the
        # invocation is a bare `--server` (no AGENT, no --harness), else pick
        # it — but fall back to a built-in launcher when an explicit --harness
        # doesn't match the default agent's harness.
        target = _resolve_default_agent_target(_global_cfg.get("default_agent"), harness)
    if server is None and not local_server_requested:
        server = _global_cfg.get("server")
    if model is None and not direct_server_cli:
        model = _global_cfg.get("model")
    if harness is None and not direct_server_cli:
        from omnigent.harness_startup_config import resolve_harness_config

        harness_default, _ = resolve_harness_config(_global_cfg)
        harness = harness_default

    # First-run smart defaults: a bare `run` with no AGENT, no --harness, and no
    # explicit persisted default → derive a harness from the *current* creds
    # (Claude→polly, else Codex, else Pi); or drop into `configure harnesses`
    # when nothing is set up. The derived pick is NOT persisted, so it tracks
    # the credentials — adding Claude later promotes a Codex-only user to polly.
    if target is None and harness is None and not direct_server_cli:
        plan = _resolve_first_run_plan()
        if plan is None:
            return  # nothing configured even after offering configure — exit cleanly
        harness = plan.harness
        target = plan.agent  # polly path for Claude; None (bare harness) for codex/pi

    # Interactive ``omnigent run`` opens the live conversation in the
    # browser by default so users discover the web UI once the server is up
    # (the accounts-mode magic-redeem auto-open used to surface this, but
    # accounts is no longer the default auth). An explicit
    # ``auto_open_conversation`` config value (true/false) always wins, so
    # users who opted out stay opted out. Headless ``-p`` one-shots stay
    # quiet unless the user explicitly opted in.
    auto_open_setting = _resolve_auto_open_conversation_setting(_global_cfg)
    auto_open_conversation = auto_open_setting if auto_open_setting is not None else prompt is None

    # NOTE: the host daemon + Omnigent server are ensured inside ``run_chat``'s
    # non-URL branch (a URL ``target`` connects directly). ``--host`` is now
    # redundant (the daemon is always ensured) and kept only as a no-op.
    del register_host

    choice = _split_resume_value(resume)
    # Capture resume-safe CLI parts before dispatch mutates target,
    # harness, or model for no-AGENT launcher mode.
    resume_parts = _build_resume_parts()
    _dispatch_run(
        target=target,
        tools=tools,
        harness=harness,
        model=model,
        prompt=prompt,
        system_prompt=system_prompt,
        server=server,
        resume_picker=choice.picker,
        resume_latest=resume_latest,
        resume_conversation_id=choice.conversation_id,
        fork_session_id=fork_session_id,
        ephemeral=ephemeral,
        log=log,
        debug_events=debug_events,
        resume_parts=resume_parts,
        auto_open_conversation=auto_open_conversation,
        server_from_cli=server_from_cli,
        model_from_cli=model_from_cli,
        acp_agent=acp_agent,
        agent=agent,
    )


class _HostGroup(click.Group):
    """
    ``host`` group that accepts a server URL as a positional argument.

    ``omnigent host <url>`` is shorthand for ``omnigent host
    --server <url>`` when ``<url>`` is URL-like or the empty local-mode
    marker. A leading positional token that matches a registered
    management subcommand (``enable``, ``disable``, ``status``, ``stop``,
    ``stop-session``, ``reset-id``) still dispatches to that subcommand, and
    other unknown tokens fall through to Click's normal unknown-command error.
    """

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        """
        Redirect a leading URL-like positional into ``--server``.

        ``omnigent host <url>`` is shorthand for ``omnigent host --server
        <url>``. We detect a leading URL-like positional with a throwaway
        option parse and, when present, rewrite the argument list to inject
        ``--server <url>`` *before* Click parses it -- so Click sees a normal
        option and never treats the URL as a would-be subcommand.

        This deliberately avoids Click's internal ``protected_args`` (made a
        read-only property in click 8.2 and slated for removal in click 9),
        so the shorthand keeps working across click versions. A leading token
        that is a registered subcommand, or not URL-like, is left untouched
        for Click's normal dispatch / unknown-command error.

        :param ctx: Click context for the ``host`` group.
        :param args: Raw argument tokens for the group.
        :returns: Remaining args after the group consumes its own.
        """
        return super().parse_args(ctx, self._rewrite_positional_server(ctx, list(args)))

    def _rewrite_positional_server(self, ctx: click.Context, args: list[str]) -> list[str]:
        """
        Rewrite a leading URL-like positional into an explicit ``--server``.

        Runs a throwaway parse of the group's own options to find the first
        positional token. When that token is URL-like (and not a registered
        subcommand), removes it from *args* and prepends ``--server <token>``;
        otherwise returns *args* unchanged so Click dispatches the subcommand
        or raises its own unknown-command error. Raises when the positional
        URL is combined with an explicit ``--server`` or with extra
        positionals.

        :param ctx: Click context for the ``host`` group.
        :param args: Raw argument tokens for the group.
        :returns: Possibly-rewritten argument tokens.
        """
        # Resilient parsing (shell completion) must keep default behavior so
        # subcommand names still complete.
        if ctx.resilient_parsing or not args:
            return args
        try:
            parser = self.make_parser(ctx)
            # A click.Group defaults to allow_interspersed_args=False, which would
            # treat an option *after* the positional URL (e.g.
            # `host <url> --non-interactive`) as an extra positional. Enable
            # interspersed parsing so trailing options are classified as options.
            parser.allow_interspersed_args = True
            opts, positionals, _ = parser.parse_args(list(args))
        except click.UsageError:
            # Malformed options: let the real parse surface the error.
            return args
        if (
            not positionals
            or positionals[0] in self.commands
            or not self._token_is_positional_server(positionals[0])
        ):
            return args
        url = positionals[0]
        if opts.get("server") is not None:
            raise click.UsageError(
                "Pass the server URL either positionally or via --server, not both."
            )
        if positionals[1:]:
            raise click.UsageError(f"Unexpected extra argument(s): {' '.join(positionals[1:])}")
        # remove() drops the first token equal to `url`. Safe because the only
        # value-taking group option (--server) triggers the conflict error above,
        # so the URL can't be some other option's value.
        remaining = list(args)
        remaining.remove(url)
        return ["--server", url, *remaining]

    def _token_is_positional_server(self, token: str) -> bool:
        """
        Return whether a token may be used as positional ``host`` server.

        The shorthand intentionally accepts only HTTP(S) server URLs and
        the empty string local-mode marker. Plain words such as
        ``"sessions"`` are more likely command typos, so Click should
        report them as unknown subcommands instead of treating them as
        remote server addresses.

        :param token: Leading positional token, e.g.
            ``"https://example.databricksapps.com"`` or ``""``.
        :returns: ``True`` if the token should bind to ``--server``.
        """
        return token == "" or _is_server_url(token)


def _prompt_stop_local_server() -> None:
    """Ask whether to also stop the detached local Omnigent server after exit.

    The local-mode host daemon spawns a detached, persistent local AP
    server (:func:`ensure_local_omnigent_server`) that survives the daemon's exit
    so sessions and the Web UI stay reachable across ``host`` / ``run``.
    Users expect Ctrl-C to stop "everything", so when a healthy local server
    is still running we prompt to stop it too. Declining — or a
    non-interactive / aborted prompt (EOF, a second Ctrl-C) — leaves it
    running. No-op when no healthy local server is found (never spawned, or
    already stopped).

    :returns: None.
    """
    url = local_server_url_if_healthy()
    if url is None:
        return
    try:
        stop = click.confirm(
            f"\nThe local server at {url} is still running so your sessions and "
            "the Web UI stay reachable across `host`/`run`.\nStop it too?",
            default=False,
        )
    except click.Abort:
        # Non-interactive stdin (EOF) or a second Ctrl-C: leave it running
        # rather than hang. ``click.confirm`` maps both to ``Abort``.
        click.echo()
        stop = False
    if stop:
        stop_local_omnigent_server()
        click.echo(f"Stopped the local server ({url}).")
    else:
        click.echo(f"Left the local server running at {url}.")


# Grace period a freshly spawned background host daemon must survive before
# `host --background` reports success. A daemon that dies on startup (bad
# server URL, missing credentials) leaves nothing on the terminal, so we wait
# this long and surface its log instead of falsely reporting success.
_BACKGROUND_HOST_GRACE_S = 2.0
# A detached process isn't ready merely because its PID survived. Wait until
# the server confirms the host row and live tunnel are online.
_BACKGROUND_HOST_REGISTRATION_GRACE_S = 30.0


def _confirm_background_host_alive(record: _HostDaemonRecord) -> None:
    """Fail loud if a freshly spawned background host daemon dies at once.

    :param record: Registry record of the spawned daemon.
    :raises click.ClickException: If the daemon exits within
        :data:`_BACKGROUND_HOST_GRACE_S`.
    """
    deadline = time.time() + _BACKGROUND_HOST_GRACE_S
    while True:
        if not _pid_alive(record.pid):
            raise click.ClickException(
                "The host daemon exited immediately after starting."
                f"{_background_host_log_detail(record.log_path)}"
            )
        if time.time() >= deadline:
            return
        time.sleep(0.1)


def _background_host_log_detail(log_path: str | None) -> str:
    """Return the host log path and a short failure tail."""
    if log_path is None:
        return ""
    path = Path(log_path)
    detail = f"\nHost log: {path}"
    try:
        tail = path.read_bytes()[-4096:].decode("utf-8", errors="replace").strip()
    except OSError:
        return detail
    if tail:
        detail += "\n--- host log tail ---\n" + "\n".join(tail.splitlines()[-12:])
    return detail


def _registration_target_display(record: _HostDaemonRecord) -> str:
    """Return the user-facing URL of the server a daemon must register with.

    The result reaches terminal output and persistent exception text, and a
    configured server URL may carry basic-auth userinfo
    (``https://user:token@host``) that daemon-target normalization preserves.
    Strip the userinfo the same way ``omnigent.cli_auth._safe_log_url`` does,
    so registration diagnostics never echo embedded credentials. The query is
    kept: ``ServerUrl`` strips arbitrary queries from the API base, and the
    display form only re-adds the non-secret ``?o=<workspace>`` selector.
    """
    from urllib.parse import urlsplit, urlunsplit

    from omnigent.util.server_url import display_server_url

    base_url = _daemon_base_url(record)
    if not base_url:
        return "the configured server"
    display = display_server_url(base_url)
    try:
        parts = urlsplit(display)
        host = parts.hostname
    except ValueError:
        return "the configured server"
    if not parts.scheme or not host:
        return "the configured server"
    # Drop only the userinfo, keeping the rest of the authority verbatim so
    # an IPv6 literal retains its brackets (``http://[::1]:6767``).
    netloc = parts.netloc.rpartition("@")[2]
    return urlunsplit((parts.scheme, netloc, parts.path, parts.query, ""))


class _HostRegistrationPending(click.ClickException):
    """The server answered but the daemon has not registered yet; it may still
    come online (e.g. a slow tunnel handshake), so callers leave it running."""


def _background_registration_timeout(
    record: _HostDaemonRecord,
    *,
    server_responded: bool,
    transport_error: str | None,
    stop_command: str,
) -> click.ClickException:
    """Build the error for a registration wait that exhausted its grace.

    :param record: Registry record of the daemon that never registered.
    :param server_responded: Whether any status probe got an HTTP answer.
    :param transport_error: Last probe transport failure, e.g.
        ``"ConnectError: [Errno 111] Connection refused"``.
    :param stop_command: Command that stops the daemon, e.g.
        ``"omnigent stop"``.
    :returns: The exception to raise — an unreachable server is named
        together with its transport failure; a server that answered gets a
        :class:`_HostRegistrationPending` naming the still-running daemon.
    """
    from omnigent.cli_diagnostics import SUPPRESS_RECOVERY_HINT_ATTR, redact_secrets

    target = _registration_target_display(record)
    log_detail = _background_host_log_detail(record.log_path)
    if not server_responded and transport_error is not None:
        exc = click.ClickException(
            f"Could not reach the Omnigent server at {target} within "
            f"{_BACKGROUND_HOST_REGISTRATION_GRACE_S:.0f}s ({transport_error}). "
            "Check that the server is running and that your `server` config "
            f"points at the right URL.{log_detail}"
        )
        # A server nothing answered at cannot be a stale-host HTTP 401
        # tunnel rejection, so the recovery hint would mislead here.
        setattr(exc, SUPPRESS_RECOVERY_HINT_ATTR, True)
        return exc
    timeout_message = (
        "The host daemon started but did not register with the server at "
        f"{target} within {_BACKGROUND_HOST_REGISTRATION_GRACE_S:.0f}s."
    )
    if not server_responded:
        return click.ClickException(f"{timeout_message}{log_detail}")
    redacted_stop_command = redact_secrets(stop_command)
    redaction_hint = (
        " Replace [REDACTED] with your configured server credentials before running "
        "the stop command."
        if redacted_stop_command != stop_command
        else ""
    )
    return _HostRegistrationPending(
        f"{timeout_message} It is still running (pid {record.pid}) and may "
        f"still register. Check it with `{cli_invocation()} host status`, or "
        f"stop it with `{redacted_stop_command}`.{redaction_hint}{log_detail}"
    )


def _confirm_background_host_registered(
    record: _HostDaemonRecord,
    *,
    stop_command: str,
    also_via: _HostDaemonRecord | None = None,
) -> None:
    """Wait until the detached daemon completes server registration.

    :param record: Daemon record whose registration to wait for.
    :param stop_command: Stop command named in the timeout error.
    :param also_via: The same daemon probed through another URL for its
        workspace, e.g. from :func:`_record_probed_through`; either URL
        reporting it online confirms registration.
    :raises click.ClickException: If the daemon exits or the grace expires
        (:class:`_HostRegistrationPending` when it may still register).
    """
    deadline = time.monotonic() + _BACKGROUND_HOST_REGISTRATION_GRACE_S
    announced = False
    server_responded = False
    last_transport_error: str | None = None
    probes = [record] if also_via is None else [record, also_via]
    while True:
        if not _pid_alive(record.pid):
            raise click.ClickException(
                "The host daemon exited before registering with the server."
                f"{_background_host_log_detail(record.log_path)}"
            )
        # Checked after the liveness check so a daemon that died during the
        # last probe is reported as exited, not as still retrying.
        if announced and time.monotonic() >= deadline:
            raise _background_registration_timeout(
                record,
                server_responded=server_responded,
                transport_error=last_transport_error,
                stop_command=stop_command,
            )
        results = [_daemon_host_status_probe(probe, timeout_s=1.0) for probe in probes]
        for result in results:
            if result is not None and result.status_code == 0:
                last_transport_error = str(result.body)
            elif result is not None:
                server_responded = True
        if any(_host_status_reports_online(result) for result in results):
            return
        if not announced:
            # Not registered on the first probe: name what the otherwise
            # silent wait is for before polling out the grace period. On
            # stderr, like the nearby progress output, so scripts capturing
            # the command's result never receive the waiting line.
            click.echo(
                "Waiting for the host daemon to register with "
                f"{_registration_target_display(record)} "
                f"(up to {_BACKGROUND_HOST_REGISTRATION_GRACE_S:.0f}s)...",
                err=True,
            )
            announced = True
        time.sleep(0.2)


def _stdin_is_tty() -> bool:
    """Return whether stdin is an interactive terminal."""
    return sys.stdin.isatty()


def _maybe_open_host_web_ui(
    server_url: str,
    *,
    non_interactive: bool,
    no_open: bool,
    open_in_desktop: bool,
    cfg: dict[str, Any] | None = None,  # type: ignore[explicit-any]
) -> None:
    """Open the host web UI when interactive and enabled."""
    if no_open or non_interactive or not _stdin_is_tty():
        return
    if cfg is None:
        cfg = _load_effective_config()
    if _resolve_auto_open_conversation_setting(cfg) is False:
        return
    from omnigent.conversation_browser import open_conversation_url
    from omnigent.host.local_server import local_server_base_path
    from omnigent.util.server_url import display_server_url

    web_url = display_server_url(server_url)
    # A local server started with --base-path serves the UI under that prefix;
    # opening the bare root renders blank (BrowserRouter basename mismatch).
    # No-op for a remote --server or an unconfigured/root local server.
    base_path = local_server_base_path(server_url)
    if base_path:
        web_url = web_url.rstrip("/") + base_path
    try:
        opened = open_conversation_url(web_url, desktop=open_in_desktop)
    except OSError:
        opened = False
    if not opened:
        click.echo(f"Open the Omnigent web UI: {web_url}", err=True)


def _run_background_host(
    server: str | None,
    *,
    stop_command: str,
    non_interactive: bool,
    no_open: bool,
    open_in_desktop: bool,
) -> None:
    """Spawn (or reuse) the detached host daemon and report it.

    The background counterpart of the foreground ``omnigent host`` body,
    selected by ``--background`` (and the whole of ``omnigent start``): the
    same daemon loop runs detached (see :func:`_ensure_host_daemon`) so the
    command returns instead of blocking.

    Sign-in stays in the foreground. The detached daemon has no terminal to
    prompt on, so a Databricks-fronted server is authenticated here, before the
    spawn — otherwise the daemon would die in the background with an opaque
    redirect error.

    :param server: Resolved Omnigent server URL, e.g.
        ``"https://example.databricksapps.com"``. ``None`` or ``""`` selects
        local mode (the daemon starts or reuses a local Omnigent server).
    :param stop_command: Command to echo for stopping this daemon, e.g.
        ``"omnigent stop"`` — each entry point suggests the teardown that
        matches how it was invoked.
    :param non_interactive: When ``True``, never launch the browser login —
        fail with the ``omnigent login`` hint instead.
    :param no_open: When ``True``, skip automatically opening the host web UI.
    :param open_in_desktop: When ``True``, open the host web UI in the desktop
        app instead of a browser.
    :raises click.ClickException: If the daemon cannot be spawned, exits
        immediately, fails to register, or (local mode) never serves its local
        Omnigent server. A daemon that is still retrying registration when the
        wait expires is left running.
    """
    if server:
        _ensure_databricks_server_auth(server, non_interactive=non_interactive)
    target = _normalize_daemon_target(server)
    previous = _find_daemon_record(target)
    _ensure_host_daemon(server or None)
    record = _find_daemon_record(target)
    same_workspace = None if record is not None else _same_workspace_daemon(server or None)
    if same_workspace is not None:
        record = same_workspace
    if record is None:
        # A local daemon may already own the requested URL under its local
        # registry key. It is reusable only after its host is online too.
        if _local_daemon_serves_target(target, server or None):
            local_record = _find_daemon_record(_LOCAL_DAEMON_MARKER)
            if local_record is not None:
                from omnigent.util.server_url import display_server_url

                _confirm_background_host_registered(local_record, stop_command=stop_command)
                click.echo(f"The local host daemon already serves {display_server_url(target)}.")
                return
        raise click.ClickException(
            "Could not spawn the background host daemon. "
            f"See {process_log_dir_reference('host')} for details."
        )
    reused = same_workspace is not None or (previous is not None and previous.pid == record.pid)
    try:
        if not reused:
            _confirm_background_host_alive(record)
        if record.mode == "local":
            # The status probe needs the daemon-owned server's loopback URL.
            server_url = _discover_local_server_url()
            _update_daemon_resolved_server_url(target, server_url)
            record = _find_daemon_record(target) or record
        else:
            server_url = _daemon_target_server_url(_normalize_daemon_target(record.target))
        # A reused same-workspace daemon may be visible through only one of the
        # two URLs, whichever this machine's credentials still work for.
        also_via = None
        if same_workspace is not None and _normalize_daemon_target(record.target) != target:
            also_via = _record_probed_through(record, target)
        _confirm_background_host_registered(record, stop_command=stop_command, also_via=also_via)
    except click.ClickException as exc:
        if not reused and not isinstance(exc, _HostRegistrationPending):
            with contextlib.suppress(click.ClickException):
                _record_daemon_stop_requested(record, reason="background_start_failed", force=True)
                _terminate_daemon(record, force=True)
        raise
    headline = _cli_style(
        "Host daemon already running" if reused else "Started the host daemon in the background",
        fg="yellow" if reused else "green",
        bold=True,
    )
    click.echo(f"{headline} (pid {record.pid}).")
    if same_workspace is not None:
        click.echo("It already connects this machine to the same workspace through another URL.")
    # User-facing: the display form (workspace /omnigent URL with ?o= when
    # known) — the API mount is an implementation detail.
    from omnigent.util.server_url import display_server_url

    _echo_host_field("server", _cli_style(display_server_url(server_url), fg="cyan"))
    if record.log_path is not None:
        _echo_host_field("log", _display_path(Path(record.log_path)))
    click.echo()
    click.echo(_cli_style("Stop it with:", dim=True))
    click.echo(f"  {_cli_style(stop_command, bold=True)}")
    _maybe_open_host_web_ui(
        server_url,
        non_interactive=non_interactive,
        no_open=no_open,
        open_in_desktop=open_in_desktop,
    )


def _echo_host_field(label: str, value: str) -> None:
    """Echo one aligned ``label: value`` detail row.

    :param label: Row label without its colon, e.g. ``"server"``.
    :param value: Row value, possibly already ANSI-styled — padding is
        applied to the label so escape codes can't skew the alignment.
    """
    click.echo(f"  {label + ':':<8}{value}")


def _host_stop_command(explicit_server: str | None) -> str:
    """Build the ``host stop`` command that mirrors how ``host`` was invoked.

    ``host`` and ``host stop`` resolve their target the same way (the
    ``--server`` value, else config, else local), so repeating the flag the
    user omitted would be noise — and repeating the one they passed keeps the
    command correct when config names a different target.

    :param explicit_server: The ``--server`` value as the user spelled it,
        e.g. ``"https://example.databricksapps.com"`` or ``""`` for local
        mode. ``None`` when the option was omitted.
    :returns: A copy-pasteable command, e.g. ``"omnigent host stop"``.
    """
    if explicit_server is None:
        return f"{cli_invocation()} host stop"
    stop_target = explicit_server if explicit_server else '""'
    return f"{cli_invocation()} host stop --server {stop_target}"


def _reset_chrome_browser_command() -> None:
    """Delete the host-owned Chrome's profile for ``omnigent host --reset-chrome-browser``."""
    from omnigent.cli_diagnostics import SUPPRESS_RECOVERY_HINT_ATTR
    from omnigent.host.chrome_browser_host import (
        ChromeBrowserInUseError,
        reset_chrome_browser_profile,
    )
    from omnigent.process_logging import data_dir

    try:
        reset = reset_chrome_browser_profile(data_dir())
    except ChromeBrowserInUseError as exc:
        # The refusal names its own fix; the stale-host hint would mislead.
        refusal = click.ClickException(str(exc))
        setattr(refusal, SUPPRESS_RECOVERY_HINT_ATTR, True)
        raise refusal from exc
    if reset:
        click.echo("Signed the Chrome browser out: its profile was deleted.")
    else:
        click.echo("This host has no Chrome browser profile to reset.")


@cli.group("host", cls=_HostGroup, invoke_without_command=True)
@click.option("--server", default=None, help="Remote omnigent server URL.")
@click.option(
    "--no-open",
    is_flag=True,
    envvar="OMNIGENT_HOST_NO_OPEN",
    show_envvar=True,
    help="Skip opening the host web UI in a browser. Sign-in may still open a browser.",
)
@click.option(
    "--open-in-desktop",
    is_flag=True,
    envvar="OMNIGENT_HOST_OPEN_IN_DESKTOP",
    show_envvar=True,
    help="Open the host web UI in the Omnigent desktop app instead of a browser.",
)
@click.option(
    "--background",
    "background",
    is_flag=True,
    default=False,
    help=(
        "Spawn the host daemon as a detached background process (returning "
        "immediately) instead of running it in the foreground. Reuses a "
        "healthy daemon if one is already up. Sign-in still happens in the "
        "foreground, before the spawn."
    ),
)
@click.option(
    "--non-interactive",
    "non_interactive",
    is_flag=True,
    default=False,
    help=(
        "Never prompt for sign-in. When the server requires auth and you "
        f"are not logged in, fail with the `{cli_invocation()} login` hint instead of "
        "launching the browser login flow. Use this in scripts and CI."
    ),
)
@click.option(
    "--chrome-browser",
    "chrome_browser",
    is_flag=True,
    default=False,
    help=(
        "Run a Chrome owned by this host for the Chrome browser tab, with its own "
        "profile. Same as `chrome_browser: host` under `host:` in config.yaml, "
        "which also covers background and desktop-started hosts."
    ),
)
@click.option(
    "--reset-chrome-browser",
    "reset_chrome_browser",
    is_flag=True,
    default=False,
    help=(
        "Sign the host-owned Chrome out by deleting its profile, then exit. Stop the "
        "host first; a running host resets from the Chrome browser tab's menu."
    ),
)
@click.pass_context
def host(
    ctx: click.Context,
    server: str | None,
    background: bool,
    no_open: bool,
    open_in_desktop: bool,
    non_interactive: bool,
    chrome_browser: bool,
    reset_chrome_browser: bool,
) -> None:
    """
    Register this machine as a host with a server.

    \b
    Examples:
      omnigent host https://omnigent-app.databricksapps.com
      omnigent host --server https://omnigent-app.databricksapps.com
      omnigent host ""   # spawn + connect to a local server
      omnigent host --background   # spawn detached, return immediately
      omnigent host --no-open   # connect without opening the web UI
      omnigent host --open-in-desktop   # open the web UI in the desktop app
      omnigent host enable   # install and start a per-user system service
      omnigent host disable  # stop and remove the per-user system service

    The server URL may be given positionally (``omnigent host
    <url>``) or via ``--server <url>``. A leading ``status``, ``stop``,
    ``enable``, ``disable``, ``stop-session``, or ``reset-id`` token still
    runs that management subcommand.

    When the target server is Databricks-fronted and you are not signed
    in, ``host`` runs the same flow ``omnigent login`` would before
    connecting (an interactive browser flow). Pass ``--non-interactive``
    to keep the old scripted behavior: fail with the login command to run
    instead of prompting. This holds for ``--background`` too: the login
    flow runs here, in your terminal, before the daemon is detached.

    :param ctx: Click invocation context. ``ctx.invoked_subcommand`` is
        set when a management subcommand such as ``"status"`` is running.
    :param server: Remote Omnigent server URL, e.g.
        ``"https://example.databricksapps.com"``. ``None`` falls back
        to config; empty string selects local mode.
    :param background: When ``True``, spawn the daemon detached and return
        instead of running the daemon loop in the foreground.
    :param no_open: When ``True``, skip automatically opening the host web UI.
    :param open_in_desktop: When ``True``, open the host web UI in the desktop
        app instead of a browser.
    :param non_interactive: When ``True``, never launch the browser login
        for an un-authed remote server — fail with the ``omnigent login``
        hint instead.
    :param chrome_browser: When ``True``, this foreground host runs its own
        Chrome for the Chrome browser tab.
    :param reset_chrome_browser: When ``True``, delete the host-owned Chrome's
        profile and exit without starting a host.
    """
    ctx.ensure_object(dict)
    ctx.obj["server"] = server
    ctx.obj["non_interactive"] = non_interactive
    if reset_chrome_browser:
        other_options = [
            name
            for name in ctx.params
            if name != "reset_chrome_browser"
            and ctx.get_parameter_source(name) is click.core.ParameterSource.COMMANDLINE
        ]
        if other_options or ctx.invoked_subcommand is not None:
            raise click.UsageError(
                "--reset-chrome-browser only resets this machine's Chrome browser profile; "
                "run it on its own, without other options or a subcommand."
            )
        _reset_chrome_browser_command()
        return
    if ctx.invoked_subcommand is not None:
        return
    # Kept before the config fallback below: `--background` echoes a `host
    # stop` command that mirrors how this command was invoked.
    explicit_server = server
    cfg = _load_effective_config()
    if server is None:
        server = cfg.get("server")
    if server:
        server = _resolve_server_url(server).api_base
    # Remote mode is decided here, before the local-mode branch reassigns
    # ``server`` to the spawned loopback URL — only a remote target needs
    # the sign-in pre-flight.
    remote_mode = bool(server)

    if background and chrome_browser:
        raise click.UsageError(
            "--chrome-browser applies to a foreground host. For a background host, set "
            "`chrome_browser: host` under `host:` in config.yaml."
        )
    if background:
        _run_background_host(
            server,
            stop_command=_host_stop_command(explicit_server),
            non_interactive=non_interactive,
            no_open=no_open,
            open_in_desktop=open_in_desktop,
        )
        return

    from omnigent.host.connect import run_host_process

    # ``host`` IS the daemon (foreground). With no server URL, start (or
    # reuse) the local Omnigent server here and connect to it; otherwise connect to
    # the given remote/local URL. Unlike the background commands, we do not
    # spawn a second daemon via ``_ensure_host_daemon``.
    target = _normalize_daemon_target(server)
    # Only true when THIS invocation started the local server (vs reusing one
    # already started by `omnigent server` or a prior host/run daemon) —
    # gates the Ctrl-C stop-server prompt so we never offer to stop a server
    # we didn't bring up.
    spawned_local_server = False
    server_still_ours = None
    if not server:
        startup = ensure_local_omnigent_server()
        server = startup.url
        spawned_local_server = startup.spawned
        server_still_ours = functools.partial(local_server_still_serves, server)
    record = _foreground_daemon_record(
        target=target,
        server_url=server,
        host_id=_load_or_create_host_id(),
    )
    previous = _claim_foreground_daemon_record(record)
    # Only offer to stop the local server after a clean stop (Ctrl-C / normal
    # exit). A connection failure (SystemExit) leaves this False so we don't
    # prompt over an error.
    stopped_cleanly = False
    workspace_lock = None
    try:
        # Sign in first when the remote server is Databricks-fronted and we
        # hold no usable credentials — otherwise the tunnel upgrade is
        # redirected to a login page and the host dies with an opaque
        # "redirected to a login page" error after several retries. On a TTY
        # this runs the browser login and continues; ``--non-interactive``
        # (or a headless invocation) fails loud with the command to run.
        if remote_mode:
            from omnigent.host.daemon_lifecycle import resolve_daemon_workspace_id

            _ensure_databricks_server_auth(server, non_interactive=non_interactive)
            from omnigent.cli_auth import pin_databricks_org_id
            from omnigent.util.server_url import is_workspace_hosted_url

            if is_workspace_hosted_url(server):
                pin_databricks_org_id(server, _selected_org_id(server))
                record = _HostDaemonRecord(
                    **{**asdict(record), "org_pin": _host_databricks_org_pin(server)}
                )
                _write_daemon_record(record)
            # A first sign-in is what records the workspace id, so check again.
            workspace_id = resolve_daemon_workspace_id(server)
            sibling = _same_workspace_daemon(
                server, host_id=record.host_id, workspace_id=workspace_id
            )
            if sibling is not None:
                _raise_live_daemon_conflict(record, sibling)
            workspace_lock = _claim_foreground_workspace(record, server, workspace_id=workspace_id)
        _maybe_open_host_web_ui(
            server,
            non_interactive=non_interactive,
            no_open=no_open,
            open_in_desktop=open_in_desktop,
            cfg=cfg,
        )
        run_host_process(
            server_url=server,
            daemon_target=target,
            server_still_ours=server_still_ours,
            chrome_browser=chrome_browser,
        )
        stopped_cleanly = True
    except KeyboardInterrupt:
        # Ctrl-C is the normal way to stop the foreground daemon — swallow it
        # so we can prompt below instead of exiting with an "Aborted!" trace.
        stopped_cleanly = True
    finally:
        # Restore the record first, so no daemon takes the workspace while a
        # stale record of this host is still on disk.
        _restore_replaced_daemon_record(record, previous)
        if workspace_lock is not None:
            workspace_lock.release()
        # Offer to stop the local server only when WE spawned it this run.
        # Not in --server mode (someone else's server), and not when we reused
        # a server started by `omnigent server` or another daemon — killing
        # that would surprise the user who brought it up independently. Users
        # expect Ctrl-C to stop "everything" they started, so the server we
        # spawned is fair game.
        if stopped_cleanly and spawned_local_server:
            _prompt_stop_local_server()


def _host_group_option(ctx: click.Context, key: str) -> str | None:
    """
    Read a group-level ``omnigent host`` option for a subcommand.

    :param ctx: Click context passed to a host subcommand.
    :param key: Group option key, e.g. ``"server"``.
    :returns: The string option value, or ``None``.
    """
    obj = ctx.obj if isinstance(ctx.obj, dict) else {}
    value = obj.get(key)
    return value if isinstance(value, str) else None


def _resolve_host_server(server: str | None) -> str | None:
    """
    Resolve a host-management server from CLI or config.

    :param server: Explicit ``--server`` value, e.g.
        ``"https://example.databricksapps.com"``. ``None`` falls back
        to config; empty string selects local mode.
    :returns: Normalized server URL, or ``None`` for local mode.
    """
    if server is None:
        configured = _load_effective_config().get("server")
        server = str(configured) if configured else None
    return _resolve_server_url(server).api_base if server else None


def _daemon_base_url(record: _HostDaemonRecord) -> str | None:
    """
    Resolve the Omnigent server URL for a daemon record.

    :param record: Daemon registry record to inspect.
    :returns: Omnigent server URL, e.g. ``"http://127.0.0.1:8123"``, or
        ``None`` when a local daemon's server cannot be discovered.
    """
    if record.mode == "local":
        # The caller sends the stored local token to this URL, so never hand it to a port
        # another user is listening on.
        if record.resolved_server_url and not local_url_has_foreign_listener(
            record.resolved_server_url.rstrip("/")
        ):
            return record.resolved_server_url.rstrip("/")
        local_url = local_server_url_if_healthy()
        return local_url.rstrip("/") if local_url else None
    return (record.server_url or record.target).rstrip("/")


def _local_daemon_serving_remote(server_url: str) -> _HostDaemonRecord | None:
    """Return the live local-mode daemon serving *server_url*, if any.

    ``host --server <url>`` refuses to start when a local-mode daemon already
    resolved to serve ``<url>`` (see :func:`_live_daemon_conflict`). ``host
    stop`` / ``host status --server <url>`` must be able to act on that same
    daemon, otherwise they report "No matching host daemon found" for the very
    daemon ``host`` calls "already running".

    :param server_url: Requested remote server URL, e.g.
        ``"https://example.databricksapps.com"``.
    :returns: The serving local-mode record, or ``None``.
    """
    local_record = _find_daemon_record(_LOCAL_DAEMON_MARKER)
    if (
        local_record is not None
        and local_record.resolved_server_url is not None
        and local_record.resolved_server_url.rstrip("/") == server_url.rstrip("/")
        and _daemon_owner_is_live(local_record)
    ):
        return local_record
    return None


def _selected_daemon_records(
    *,
    server: str | None,
    all_targets: bool,
    default_all: bool,
) -> list[_HostDaemonRecord]:
    """
    Select daemon records for a host-management command.

    :param server: Explicit ``--server`` value, e.g.
        ``"https://example.databricksapps.com"``. ``None`` may mean
        all targets or config/local depending on ``default_all``.
    :param all_targets: Whether ``--all`` was passed.
    :param default_all: Whether no selector should mean all records.
    :returns: Matching daemon records.
    :raises click.ClickException: If ``--server`` and ``--all`` conflict.
    """
    if all_targets and server is not None:
        raise click.ClickException("Use either --server or --all, not both.")
    if all_targets or (server is None and default_all):
        return _list_daemon_records()
    resolved = _resolve_host_server(server)
    target = _normalize_daemon_target(resolved)
    record = _find_daemon_record(target)
    if record is not None:
        return [record]
    # No server-target record — but `host --server <url>` also treats a
    # local-mode daemon serving <url> as "already running". Match it here so a
    # user who runs the exact `host stop --server <url>` the start error points
    # them at is not told "No matching host daemon found".
    if resolved is not None:
        local = _local_daemon_serving_remote(resolved)
        if local is not None:
            return [local]
        # `host --server <url>` also reuses a daemon on another URL for the
        # same workspace, so stop/status must find that daemon too.
        same_workspace = _same_workspace_daemon(resolved)
        if same_workspace is not None:
            return [same_workspace]
    return []


# Per-process header cache keyed on base_url. _remote_headers() resolves
# Databricks SDK credentials which can take ~3 s (SDK shelling out to the
# Databricks CLI). Within a single CLI invocation the token is valid, so
# resolving once and reusing it is safe. The lock serialises concurrent
# resolution for the same URL (two threads must not both pay the cost).
_host_http_headers_cache: dict[tuple[str, str | None], dict[str, str]] = {}
_host_http_headers_lock = threading.Lock()


def _trust_env_for(base_url: str) -> bool:
    """
    Report whether calls to *base_url* should honor environment proxies.

    A proxy resolves ``127.0.0.1`` against itself, so it can never reach
    our local server; loopback targets opt out of proxying entirely.

    :param base_url: Server base URL, e.g. ``"http://127.0.0.1:6767"``.
    :returns: ``False`` for a loopback target, ``True`` otherwise.
    """
    from omnigent_client._http import is_loopback_url

    return not is_loopback_url(base_url)


def _is_loopback_base_url(base_url: str) -> bool:
    """
    Report whether *base_url* targets this machine's loopback interface.

    :param base_url: Server base URL, e.g. ``"http://127.0.0.1:6767"``.
    :returns: ``True`` for loopback targets, ``False`` otherwise.
    """
    from omnigent_client._http import is_loopback_url

    return is_loopback_url(base_url)


def _host_http_json(
    *,
    base_url: str,
    method: str,
    path: str,
    params: dict[str, str | int] | None = None,
    json_body: _HostJsonObject | None = None,
    timeout_s: float = 10.0,
    host_id: str | None = None,
    wait_out_rate_limits: bool = False,
) -> _HostHttpResult:
    """
    Send one management request to an Omnigent server.

    :param base_url: Omnigent server base URL, e.g.
        ``"https://example.databricksapps.com"``.
    :param method: HTTP method, e.g. ``"GET"`` or ``"POST"``.
    :param path: Request path beginning with ``/``, e.g.
        ``"/v1/hosts/host_abc"``.
    :param params: Optional query parameters, e.g. ``{"limit": 1000}``.
    :param json_body: Optional JSON body, e.g.
        ``{"type": "stop_session", "data": {}}``.
    :param timeout_s: Request timeout in seconds, e.g. ``2.0`` for a
        quick liveness probe. Defaults to ``10.0`` for management calls.
    :param host_id: The host this request is scoped to (host-control, or a
        host-backed session event like stop_session), so it reaches the replica
        holding that host's tunnel. ``None`` for non-host-scoped calls; the
        builder emits the routing header only on the workspace-hosted server.
    :param wait_out_rate_limits: Wait out a 429 and send again, as the CLI's other
        clients do, until the retry budget is spent.
    :returns: Decoded HTTP result.
    """
    import httpx

    from omnigent.chat import _remote_headers
    from omnigent.server_rejection import RateLimitRetryingClient, server_rejection

    try:
        # Cache the resolved headers per (base_url, host_id): the auth resolution
        # is the expensive part (token mint / CLI shell-out), and the slice-key
        # varies by the host a call is scoped to, so both belong in the key.
        cache_key = (base_url, host_id)
        if cache_key not in _host_http_headers_cache:
            with _host_http_headers_lock:
                if cache_key not in _host_http_headers_cache:
                    _host_http_headers_cache[cache_key] = _remote_headers(
                        server_url=base_url, host_id=host_id
                    )
        headers = _host_http_headers_cache[cache_key]
        client_type = RateLimitRetryingClient if wait_out_rate_limits else httpx.Client
        with client_type(
            base_url=base_url,
            headers=headers,
            timeout=timeout_s,
            trust_env=_trust_env_for(base_url),
        ) as client:
            resp = client.request(method, path, params=params, json=json_body)
    except (httpx.HTTPError, OSError, ImportError) as exc:
        # httpx raises ImportError while building the client when the ambient
        # environment selects a proxy whose optional extra is missing (e.g. an
        # ``ALL_PROXY=socks5://…`` shell without ``httpx[socks]`` installed).
        return _HostHttpResult(
            status_code=0,
            body=f"{type(exc).__name__}: {exc}",
            # Nothing accepted the connection at a loopback address: the
            # local server is gone, not merely slow (ReadTimeout) or erroring
            # (HTTP status). Remote connect failures stay ``False`` — DNS
            # hiccups, network blips, or TLS faults can be transient against
            # a live server, so callers keep the loud ``--force`` guidance.
            unreachable=(
                _is_loopback_base_url(base_url)
                and isinstance(exc, (httpx.ConnectError, ConnectionRefusedError))
            ),
        )
    body: _HostJsonObject | str
    try:
        decoded = resp.json()
    except ValueError:
        body = resp.text
    else:
        body = cast(_HostJsonObject, decoded) if isinstance(decoded, dict) else str(decoded)
    return _HostHttpResult(
        status_code=resp.status_code, body=body, rejection=server_rejection(resp)
    )


def _host_error_text(body: _HostJsonObject | str) -> str:
    """
    Extract a concise error string from an Omnigent response body.

    :param body: Response body decoded by :func:`_host_http_json`.
    :returns: Human-readable error text.
    """
    if isinstance(body, str):
        return body[:400]
    detail = body.get("detail")
    if isinstance(detail, str):
        return detail
    error = body.get("error")
    if isinstance(error, dict):
        message = error.get("message")
        if isinstance(message, str):
            return message
    return json.dumps(body)[:400]


def _daemon_session_request_params(
    *,
    connected_only: bool,
    after: str | None,
    kind: Literal["default", "sub_agent"] = "default",
    visibility: Literal["all", "mine"] = "all",
) -> dict[str, str | int]:
    """
    Build query parameters for one sessions page.

    :param connected_only: When ``True``, ask the server for connected
        sessions only.
    :param after: Optional cursor from the prior page, e.g.
        ``"conv_abc123"``.
    :param kind: Session kind to fetch; the server omits sub-agents by default.
    :param visibility: Which sessions to list: ``"mine"`` for the caller's
        own, ``"all"`` for every session the caller can read.
    :returns: Query parameters for ``GET /v1/sessions``.
    """
    params: dict[str, str | int] = {
        "limit": 1000,
        "include_archived": "true",
        "visibility": visibility,
    }
    if kind != "default":
        params["kind"] = kind
    if connected_only:
        params["connected"] = "true"
    if after is not None:
        params["after"] = after
    return params


def _decode_sessions_page(
    result: _HostHttpResult,
) -> _SessionsPageResult:
    """
    Decode one ``GET /v1/sessions`` response page.

    :param result: HTTP result returned by :func:`_host_http_json`.
    :returns: Decoded page result. ``error`` is ``None`` on success.
    """
    if result.status_code == 0:
        return _SessionsPageResult(
            sessions=[],
            last_id=None,
            has_more=False,
            error=f"session list failed: {_host_error_text(result.body)}",
            unreachable=result.unreachable,
        )
    if result.status_code >= 400:
        return _SessionsPageResult(
            sessions=[],
            last_id=None,
            has_more=False,
            error=(f"session list failed ({result.status_code}): {_host_error_text(result.body)}"),
            # No producer sets ``unreachable`` alongside an HTTP status today;
            # propagate defensively so a future one is not silently dropped.
            unreachable=result.unreachable,
        )
    if not isinstance(result.body, dict):
        return _SessionsPageResult(
            sessions=[],
            last_id=None,
            has_more=False,
            error="session list returned a non-object response",
        )
    data = result.body.get("data")
    if not isinstance(data, list):
        return _SessionsPageResult(
            sessions=[],
            last_id=None,
            has_more=False,
            error="session list returned a malformed data field",
        )
    rows = [s for s in data if isinstance(s, dict)]
    last_id = result.body.get("last_id")
    has_more = result.body.get("has_more")
    return _SessionsPageResult(
        sessions=rows,
        last_id=last_id if isinstance(last_id, str) and last_id else None,
        has_more=has_more if isinstance(has_more, bool) else False,
        error=None,
    )


def _fetch_session_pages(
    *,
    base_url: str,
    connected_only: bool,
    kind: Literal["default", "sub_agent"] = "default",
    visibility: Literal["all", "mine"] = "all",
) -> _SessionPagesResult:
    """
    Fetch every available session page from a server.

    :param base_url: Omnigent server base URL, e.g.
        ``"https://example.databricksapps.com"``.
    :param connected_only: When ``True``, ask the server for connected
        sessions only.
    :param kind: Session kind to fetch, e.g. ``"sub_agent"``.
    :param visibility: Which sessions to list, e.g. ``"mine"``; see
        :func:`_daemon_session_request_params`.
    :returns: Accumulated sessions result. ``error`` is ``None`` on success.
    """
    after: str | None = None
    sessions: list[_HostSessionRow] = []
    while True:
        page_result = _host_http_json(
            base_url=base_url,
            method="GET",
            path="/v1/sessions",
            params=_daemon_session_request_params(
                connected_only=connected_only,
                after=after,
                kind=kind,
                visibility=visibility,
            ),
        )
        page = _decode_sessions_page(page_result)
        if page.error is not None:
            # A server that already served a page is provably alive, so a
            # mid-pagination failure is never ``unreachable``: only the very
            # first request (``after is None``) may carry the flag through.
            return _SessionPagesResult(
                sessions=[],
                error=page.error,
                unreachable=page.unreachable and after is None,
            )
        sessions.extend(page.sessions)
        if not page.has_more or page.last_id is None:
            return _SessionPagesResult(sessions=sessions, error=None)
        after = page.last_id


def _local_server_confirmed_dead() -> bool:
    """
    Report whether the recorded local server process is confirmed dead.

    A failed ``/health`` probe alone must not count: a live-but-slow server
    misses the 2s probe too, and ``local_server_url_if_healthy`` collapses
    both cases to ``None``. Only a missing pidfile or a recorded PID that
    no longer runs proves the server is gone rather than slow.

    :returns: ``True`` when no recorded local server process is alive.
    """
    from omnigent.host.local_server import _LOCAL_SERVER_PID_PATH, _read_local_server_pid_file

    if not _LOCAL_SERVER_PID_PATH.exists():
        # No pidfile means no recorded server that could still be alive.
        return True
    existing = _read_local_server_pid_file()
    if existing is None:
        # The pidfile exists but is unreadable/corrupt: the server's state
        # is unknown, not provably dead — keep the loud ``--force`` path.
        return False
    pid, _port = existing
    return not _pid_alive(pid)


def _daemon_owned_sessions(
    sessions: list[_HostSessionRow],
    *,
    host_id: str,
    sub_agents: list[_HostSessionRow],
) -> list[_HostSessionRow]:
    """
    Select the sessions a daemon's host runs, optionally with their sub-agents.

    A sub-agent carries no host id of its own: it runs on its parent's host.
    A sub-agent joins when its parent chain reaches
    a session this host owns, so a stop reaches children mid-turn.

    :param sessions: Session rows from the server, e.g. ``[{"id": "conv_1", ...}]``.
    :param host_id: Host id the daemon advertises, e.g. ``"host_abc123"``.
    :param sub_agents: Rows fetched with ``kind=sub_agent``; list rows have no kind field.
    :returns: Owned session rows, parents before their children.
    """
    owned = [s for s in sessions if s.get("host_id") == host_id]
    owned_ids = {s.get("id") for s in owned}
    pending = [s for s in sub_agents if s.get("id") not in owned_ids]
    grew = True
    while grew and pending:
        grew = False
        still_pending: list[_HostSessionRow] = []
        for session in pending:
            if session.get("parent_session_id") in owned_ids:
                owned.append(session)
                owned_ids.add(session.get("id"))
                grew = True
            else:
                still_pending.append(session)
        pending = still_pending
    return owned


def _host_session_visibility(base_url: str) -> Literal["all", "mine"]:
    """
    Pick the session-list scope that finds a daemon's host sessions.

    Launching a runner on a host takes owner access to the session, so an
    ordinary user's host sessions are all in their own ``"mine"`` list, while
    ``"all"`` makes the server read every session they can see, everyone's
    shared ones included. Administrators pass that check for sessions they
    don't own, so they keep ``"all"``, as does a caller ``GET /v1/me`` doesn't
    confirm as a non-administrator. So does a server that doesn't advertise
    ``session_list_scoped_archives`` in ``GET /v1/info``, because it drops
    archived rows from ``"mine"`` lists.

    :param base_url: Omnigent server base URL, e.g. ``"https://example.com"``.
    :returns: ``"mine"`` when the server keeps archived rows in owner-scoped
        lists and the caller is not an administrator, otherwise ``"all"``.
    """
    info = _host_http_json(base_url=base_url, method="GET", path="/v1/info")
    info_body = info.body if info.status_code == 200 else None
    if not (isinstance(info_body, dict) and info_body.get("session_list_scoped_archives") is True):
        return "all"
    me = _host_http_json(base_url=base_url, method="GET", path="/v1/me")
    me_body = me.body if me.status_code == 200 else None
    return "mine" if isinstance(me_body, dict) and me_body.get("is_admin") is False else "all"


def _sessions_for_daemon(
    record: _HostDaemonRecord,
    *,
    connected_only: bool = False,
    include_sub_agents: bool = False,
) -> _DaemonSessionsResult:
    """
    Fetch sessions owned by a daemon's host id.

    :param record: Daemon record whose sessions should be listed.
    :param connected_only: When ``True``, ask the server for connected
        sessions only.
    :param include_sub_agents: When ``True``, also return sub-agent sessions
        of the daemon's sessions.
    :returns: Sessions result. ``error`` is ``None`` on success.
    """
    base_url = _daemon_base_url(record)
    if base_url is None:
        # Local mode with no healthy server on record. A failed ``/health``
        # probe may just be a slow or briefly erroring server, so "gone" is
        # claimed only when the recorded server process is confirmed dead;
        # otherwise the caller keeps the loud ``--force`` guidance.
        return _DaemonSessionsResult(
            base_url=None,
            sessions=[],
            error="local Omnigent server is not reachable",
            unreachable=_local_server_confirmed_dead(),
        )
    host_id = record.host_id or _load_existing_host_id()
    if not host_id:
        return _DaemonSessionsResult(
            base_url=base_url,
            sessions=[],
            error="host id is not available in local config",
        )
    visibility = _host_session_visibility(base_url)
    pages = _fetch_session_pages(
        base_url=base_url,
        connected_only=connected_only,
        visibility=visibility,
    )
    if pages.error is not None:
        return _DaemonSessionsResult(
            base_url=base_url,
            sessions=[],
            error=pages.error,
            unreachable=pages.unreachable,
        )
    sub_agents: list[_HostSessionRow] = []
    if include_sub_agents:
        children = _fetch_session_pages(
            base_url=base_url,
            connected_only=connected_only,
            kind="sub_agent",
            visibility=visibility,
        )
        if children.error is not None:
            # The root listing succeeded, so a child-list failure is not proof
            # the server is dead. Keep the daemon running until the drain succeeds.
            return _DaemonSessionsResult(base_url=base_url, sessions=[], error=children.error)
        sub_agents = children.sessions
    owned = _daemon_owned_sessions(
        pages.sessions,
        host_id=host_id,
        sub_agents=sub_agents,
    )
    return _DaemonSessionsResult(base_url=base_url, sessions=owned, error=None)


def _runner_online_map(
    *,
    base_url: str,
    sessions: list[_HostSessionRow],
) -> dict[str, bool | None]:
    """
    Resolve live runner connectivity for sessions.

    :param base_url: Omnigent server base URL, e.g.
        ``"https://example.databricksapps.com"``.
    :param sessions: Session rows containing ``runner_id`` values.
    :returns: Map of ``runner_id`` to ``True`` / ``False``. ``None``
        means the runner status could not be resolved.
    """
    from omnigent.harnesses.claude_native.bridge import url_component

    runner_ids = sorted(
        {
            runner_id
            for session in sessions
            if isinstance((runner_id := session.get("runner_id")), str) and runner_id
        }
    )
    # A runner is spawned on exactly one host; its status endpoint reads the
    # in-memory tunnel registry, so the check must reach that host's replica or
    # it reports the runner offline. The session rows carry each runner's host.
    runner_host: dict[str, str] = {}
    for session in sessions:
        rid = session.get("runner_id")
        host = session.get("host_id")
        if isinstance(rid, str) and rid and isinstance(host, str) and host:
            runner_host.setdefault(rid, host)
    statuses: dict[str, bool | None] = {}
    for runner_id in runner_ids:
        result = _host_http_json(
            base_url=base_url,
            method="GET",
            path=f"/v1/runners/{url_component(runner_id)}/status",
            host_id=runner_host.get(runner_id),
        )
        if result.status_code == 200 and isinstance(result.body, dict):
            online = result.body.get("online")
            statuses[runner_id] = online if isinstance(online, bool) else None
        else:
            statuses[runner_id] = None
    return statuses


def _annotate_sessions_with_runner_online(
    *,
    base_url: str,
    sessions: list[_HostSessionRow],
) -> list[_HostSessionRow]:
    """
    Add ``runner_online`` to session rows.

    :param base_url: Omnigent server base URL, e.g.
        ``"https://example.databricksapps.com"``.
    :param sessions: Session rows returned by ``GET /v1/sessions``.
    :returns: Copies of the session rows with ``runner_online`` added.
    """
    statuses = _runner_online_map(base_url=base_url, sessions=sessions)
    annotated: list[_HostSessionRow] = []
    for session in sessions:
        runner_id = session.get("runner_id")
        runner_online = statuses.get(runner_id) if isinstance(runner_id, str) else None
        annotated.append({**session, "runner_online": runner_online})
    return annotated


def _base_daemon_status_payload(record: _HostDaemonRecord) -> _HostPayload:
    """
    Build daemon metadata for status output.

    :param record: Daemon registry record to inspect.
    :returns: JSON-serializable daemon metadata.
    """
    base_url = _daemon_base_url(record)
    host_id = record.host_id or _load_existing_host_id()
    return {
        "target": record.target,
        "mode": record.mode,
        "server_url": base_url,
        "pid": record.pid,
        "process": "online" if _pid_is_recorded_daemon(record) else "offline",
        "log_path": record.log_path,
        "host_id": host_id,
        "host_status": None,
        "sessions": [],
        "error": None,
    }


def _add_daemon_host_status(
    payload: _HostPayload,
) -> None:
    """
    Add host status or host status error to a daemon payload.

    :param payload: Payload from :func:`_base_daemon_status_payload`.
    """
    # A dead process cannot have an online tunnel — skip the round-trip.
    if payload.get("process") != "online":
        payload["host_status"] = "offline"
        return
    base_url = payload.get("server_url")
    host_id = payload.get("host_id")
    if not isinstance(base_url, str):
        payload["error"] = "local Omnigent server is not reachable"
        return
    if not isinstance(host_id, str) or not host_id:
        payload["error"] = "host id is not available in local config"
        return
    from omnigent.harnesses.claude_native.bridge import url_component

    host_result = _host_http_json(
        base_url=base_url,
        method="GET",
        path=f"/v1/hosts/{url_component(host_id)}",
        host_id=host_id,
    )
    if host_result.status_code == 200 and isinstance(host_result.body, dict):
        status = host_result.body.get("status")
        payload["host_status"] = status if isinstance(status, str) else None
    elif host_result.status_code == 0:
        payload["error"] = f"host status failed: {_host_error_text(host_result.body)}"
    elif host_result.status_code >= 400:
        payload["error"] = (
            f"host status failed ({host_result.status_code}): {_host_error_text(host_result.body)}"
        )


def _add_daemon_sessions(
    payload: _HostPayload,
    record: _HostDaemonRecord,
    *,
    connected_sessions_only: bool,
) -> None:
    """
    Add owned sessions and runner connectivity to a daemon payload.

    :param payload: Payload from :func:`_base_daemon_status_payload`.
    :param record: Daemon registry record to inspect.
    :param connected_sessions_only: Whether session listing should use
        the server's connected filter.
    """
    sessions_result = _sessions_for_daemon(
        record,
        connected_only=connected_sessions_only,
    )
    sessions = sessions_result.sessions
    if sessions_result.base_url is not None and sessions:
        sessions = _annotate_sessions_with_runner_online(
            base_url=sessions_result.base_url,
            sessions=sessions,
        )
    payload["sessions"] = cast(_HostJsonValue, sessions)
    if sessions_result.error is not None and payload["error"] is None:
        payload["error"] = sessions_result.error


def _daemon_status_payload(
    record: _HostDaemonRecord,
    *,
    include_sessions: bool,
    connected_sessions_only: bool,
) -> _HostPayload:
    """
    Build a display payload for one daemon.

    :param record: Daemon registry record to inspect.
    :param include_sessions: Whether to include session rows.
    :param connected_sessions_only: Whether session listing should use
        the server's connected filter.
    :returns: JSON-serializable status payload.
    """
    payload = _base_daemon_status_payload(record)
    _add_daemon_host_status(payload)
    if include_sessions:
        _add_daemon_sessions(
            payload,
            record,
            connected_sessions_only=connected_sessions_only,
        )
    return payload


def _host_console() -> Console:
    """
    Build the Rich console used by host management output.

    :returns: A :class:`rich.console.Console` configured for predictable
        CLI rendering.
    """
    return Console(highlight=False)


def _host_table(title: str) -> Table:
    """
    Build a host CLI table with the shared style.

    :param title: Table title, e.g. ``"Host daemons"``.
    :returns: A :class:`rich.table.Table` ready for columns and rows.
    """
    return Table(
        title=title,
        box=box.SIMPLE_HEAVY,
        border_style="dim",
        header_style="bold cyan",
        show_edge=False,
    )


def _host_display_value(value: _HostJsonValue, *, missing: str = "-") -> str:
    """
    Convert optional payload values into display text.

    :param value: Payload value, e.g. ``None`` or ``"runner_abc"``.
    :param missing: Text to use when *value* is absent, e.g. ``"-"``.
    :returns: Display string.
    """
    if value is None:
        return missing
    text = str(value)
    return text if text else missing


def _host_shorten(text: _HostJsonValue, *, max_chars: int) -> str:
    """
    Shorten long daemon, session, and runner identifiers for terminal display.

    :param text: Value to shorten, e.g. ``"conv_abcdef123456"``.
    :param max_chars: Maximum display width, e.g. ``24``.
    :returns: The original text if it fits, otherwise a middle-truncated
        string.
    """
    value = _host_display_value(text)
    if len(value) <= max_chars:
        return value
    if max_chars <= 2:
        # Too narrow for a head + ellipsis + tail; middle-truncation with a
        # 1-char tail would overflow the budget, so only ever show the head.
        return value[:max_chars]
    head = max(1, (max_chars - 1) // 2)
    tail = max_chars - head - 1
    return f"{value[:head]}…{value[-tail:]}"


def _host_truncate(text: _HostJsonValue, *, max_chars: int) -> str:
    """
    Truncate long text from the right for compact terminal display.

    :param text: Value to truncate, e.g. an Omnigent error message.
    :param max_chars: Maximum display width, e.g. ``96``.
    :returns: The original text if it fits, otherwise a right-truncated
        string ending in an ellipsis.
    """
    value = _host_display_value(text)
    if len(value) <= max_chars:
        return value
    if max_chars <= 1:
        return value[:max_chars]
    return f"{value[: max_chars - 1]}…"


def _host_markup(text: _HostJsonValue, *, missing: str = "-") -> str:
    """
    Escape dynamic values before embedding them in Rich markup.

    :param text: Value to render, e.g. a session title containing ``"["``.
    :param missing: Text to use when *text* is absent, e.g. ``"-"``.
    :returns: Markup-safe display text.
    """
    from rich.markup import escape

    return escape(_host_display_value(text, missing=missing))


_HOST_LINK_UNSAFE_CHARS = frozenset(" \t\n\r\x7f[]")


def _host_link_safe(url: str) -> bool:
    """
    Report whether a URL can be embedded in Rich link markup.

    Whitespace and control characters break the OSC 8 sequence, and square
    brackets terminate the ``[link=...]`` tag early.

    :param url: Candidate hyperlink target, e.g. ``"https://example.com"``.
    :returns: ``True`` when the URL is safe to embed.
    """
    return bool(url) and not any(char in _HOST_LINK_UNSAFE_CHARS or char < " " for char in url)


def _host_display_url(value: _HostJsonValue) -> _HostJsonValue:
    """Map a server-URL payload value to its user-facing display form.

    Human-rendered rows show the workspace ``/omnigent`` URL (with ``?o=``
    when known) instead of the internal API mount; non-URL values (the
    local daemon marker, ``None``) pass through. JSON output keeps the raw
    wire values — only apply this at render time.

    :param value: Candidate URL, e.g.
        ``"https://ws.databricks.com/api/2.0/omnigent"``.
    :returns: The display URL, or *value* unchanged when it is not a URL.
    """
    if isinstance(value, str) and value.startswith(("http://", "https://")):
        from omnigent.util.server_url import display_server_url

        return display_server_url(value)
    return value


def _host_link_target(value: _HostJsonValue) -> str | None:
    """
    Build a hyperlink target from a server URL.

    :param value: Candidate URL, e.g. ``"https://example.com"``.
    :returns: The URL when it can be linked, otherwise ``None``.
    """
    url = _host_display_value(value, missing="")
    if not url.startswith(("http://", "https://")):
        return None
    return url if _host_link_safe(url) else None


def _host_log_link_target(value: _HostJsonValue) -> str | None:
    """
    Build a ``file://`` hyperlink target from a daemon log path.

    :param value: Candidate log path, e.g. ``"/tmp/daemon.log"``.
    :returns: The file URI when it can be linked, otherwise ``None``.
    """
    path_text = _host_display_value(value, missing="")
    if not path_text:
        return None
    try:
        url = Path(path_text).absolute().as_uri()
    except ValueError:
        return None
    return url if _host_link_safe(url) else None


def _host_linked(text: str, *, target: str | None) -> str:
    """
    Render display text as an explicit terminal hyperlink.

    Terminals guess where a bare URL ends, so a shortened URL or one that
    fills the line is opened with the surrounding status text glued on. An
    OSC 8 link carries the real target and its exact bounds instead, which
    lets the visible text stay shortened without breaking the click.

    :param text: Display text, possibly shortened to fit the terminal.
    :param target: Hyperlink target, or ``None`` to render plain text.
    :returns: Rich markup for the display text.
    """
    escaped = _host_markup(text)
    if target is None:
        return escaped
    return f"[link={target}]{escaped}[/link]"


def _host_target_label(payload: _HostPayload, *, width: int) -> str:
    """
    Build a compact daemon target label.

    :param payload: Payload from :func:`_daemon_status_payload`.
    :param width: Maximum label width, e.g. ``48``.
    :returns: Compact target label for headers and error rows.
    """
    target = _host_display_value(_host_display_url(payload.get("target")))
    server_url = _host_display_url(payload.get("server_url"))
    if target == _LOCAL_DAEMON_MARKER and server_url:
        target = f"local ({server_url})"
    return _host_shorten(target, max_chars=width)


def _host_status_style(value: _HostJsonValue) -> str:
    """
    Pick a Rich style for a daemon, host, or session status.

    :param value: Status value, e.g. ``"online"``, ``"idle"``, or
        ``"failed"``.
    :returns: Rich style name for the value.
    """
    status = _host_display_value(value).lower()
    if status in {"online", "connected", "running", "idle"}:
        return "green"
    if status in {"offline", "failed", "error", "unknown"}:
        return "red"
    return "yellow"


def _host_runner_state(session: _HostSessionRow) -> str:
    """
    Return a display state for the session's bound runner.

    :param session: Session row, e.g.
        ``{"runner_id": "runner_abc", "runner_online": True}``.
    :returns: ``"online"``, ``"offline"``, or ``"unknown"``.
    """
    runner_id = session.get("runner_id")
    if not isinstance(runner_id, str) or not runner_id:
        return "unknown"
    runner_online = session.get("runner_online")
    if runner_online is True:
        return "online"
    if runner_online is False:
        return "offline"
    return "unknown"


def _host_sessions_table_widths(
    *, console_width: int, sessions: list[_HostJsonValue]
) -> _HostSessionsTableWidths:
    """
    Compute compact sessions table widths for the available terminal space.

    :param console_width: Console width in cells, e.g. ``120``.
    :param sessions: Raw session payloads from status data.
    :returns: Column widths that prefer full IDs when they fit.
    """
    rows = [session for session in sessions if isinstance(session, dict)]
    full_session_id = max(
        [len("Session ID"), *[len(_host_display_value(row.get("id"))) for row in rows]]
    )
    full_runner_id = max(
        [len("Runner ID"), *[len(_host_display_value(row.get("runner_id"))) for row in rows]]
    )
    min_title = 12
    # Padding, separators, and the fixed State / Runner columns consume
    # space that is not represented by the three variable-width columns.
    table_chrome = 34
    full_ids_fit = console_width >= full_session_id + full_runner_id + min_title + table_chrome
    session_id = full_session_id if full_ids_fit else min(full_session_id, 18)
    runner_id = full_runner_id if full_ids_fit else min(full_runner_id, 20)
    title = max(min_title, min(console_width - session_id - runner_id - table_chrome, 60))
    workspace = 48 if console_width >= session_id + runner_id + title + table_chrome + 50 else None
    return _HostSessionsTableWidths(
        session_id=session_id,
        runner_id=runner_id,
        title=title,
        workspace=workspace,
    )


def _add_host_payload_sessions_table(console: Console, payload: _HostPayload) -> None:
    """
    Render one daemon's owned sessions as a compact table.

    :param console: Rich console returned by :func:`_host_console`.
    :param payload: Payload from :func:`_daemon_status_payload`.
    """
    raw_sessions = payload.get("sessions")
    sessions = raw_sessions if isinstance(raw_sessions, list) else []
    if not sessions:
        console.print("  [dim]No owned sessions found.[/dim]")
        return
    table = _host_table("Sessions")
    widths = _host_sessions_table_widths(console_width=console.width, sessions=sessions)
    table.add_column(
        "Session ID",
        style="bold",
        overflow="ellipsis",
        no_wrap=True,
        max_width=widths.session_id,
    )
    table.add_column("State", width=7, no_wrap=True)
    table.add_column("Runner", width=7, no_wrap=True)
    table.add_column(
        "Runner ID",
        overflow="ellipsis",
        no_wrap=True,
        max_width=widths.runner_id,
    )
    table.add_column(
        "Title",
        overflow="ellipsis",
        no_wrap=True,
        max_width=widths.title,
    )
    if widths.workspace is not None:
        table.add_column(
            "Workspace",
            overflow="ellipsis",
            no_wrap=True,
            max_width=widths.workspace,
        )
    for session in sessions:
        if not isinstance(session, dict):
            continue
        session_row = session
        status = _host_display_value(session_row.get("status"), missing="unknown")
        runner_state = _host_runner_state(session_row)
        row = [
            _host_shorten(session_row.get("id"), max_chars=widths.session_id),
            f"[{_host_status_style(status)}]{status}[/]",
            f"[{_host_status_style(runner_state)}]{runner_state}[/]",
            _host_shorten(session_row.get("runner_id"), max_chars=widths.runner_id),
            _host_truncate(
                session_row.get("title"),
                max_chars=widths.title,
            ),
        ]
        if widths.workspace is not None:
            row.append(_host_shorten(session_row.get("workspace"), max_chars=widths.workspace))
        table.add_row(*row)
    console.print(table)


def _echo_daemon_payloads(payloads: list[_HostPayload]) -> None:
    """
    Render host status as one block per daemon target.

    :param payloads: Payloads from :func:`_daemon_status_payload`.
    """
    console = _host_console()
    if not payloads:
        console.print("[dim]No host daemons found.[/dim]")
        return
    for idx, payload in enumerate(payloads):
        if idx:
            console.print()
        target = _host_target_label(payload, width=max(24, min(console.width - 2, 96)))
        process = _host_display_value(payload.get("process"), missing="unknown")
        host_status = _host_display_value(payload.get("host_status"), missing="unknown")
        server_link = _host_link_target(_host_display_url(payload.get("server_url")))
        target_link = server_link or _host_link_target(_host_display_url(payload.get("target")))
        console.print(f"[bold cyan]{_host_linked(target, target=target_link)}[/bold cyan]")
        console.print(
            "  "
            f"mode={_host_markup(payload.get('mode'))}  "
            f"pid={_host_markup(payload.get('pid'))}  "
            f"process=[{_host_status_style(process)}]{process}[/]  "
            f"host=[{_host_status_style(host_status)}]{host_status}[/]"
        )
        server_text = _host_shorten(
            _host_display_url(payload.get("server_url")),
            max_chars=max(24, console.width - 11),
        )
        console.print(f"  server={_host_linked(server_text, target=server_link)}")
        console.print(f"  host_id={_host_markup(payload.get('host_id'))}")
        if payload.get("log_path"):
            log_text = _host_shorten(
                payload.get("log_path"),
                max_chars=max(24, console.width - 8),
            )
            log_link = _host_log_link_target(payload.get("log_path"))
            console.print(f"  log={_host_linked(log_text, target=log_link)}")
        if payload.get("error"):
            message = _host_truncate(
                payload.get("error"),
                max_chars=max(24, console.width - 10),
            )
            console.print(f"  [red]error={_host_markup(message)}[/red]")
        _add_host_payload_sessions_table(console, payload)


@host.command("enable")
@click.option("--server", default=None, help="Server target for the persistent service.")
@click.option(
    "--non-interactive",
    is_flag=True,
    default=False,
    help="Do not launch browser sign-in while preparing the service.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Replace a running host now, even mid-turn.",
)
@click.pass_context
def host_enable(
    ctx: click.Context,
    server: str | None,
    non_interactive: bool,
    force: bool,
) -> None:
    """Install and start the host as a per-user system service.

    :param ctx: Click context carrying group-level options.
    :param server: Optional server target; empty selects local mode.
    :param non_interactive: Fail instead of launching browser sign-in.
    :param force: Replace a running host without waiting for its running turns.
    """
    if server is None:
        server = _host_group_option(ctx, "server")
    resolved_server = _resolve_host_server(server)
    group_obj = ctx.obj if isinstance(ctx.obj, dict) else {}
    non_interactive = non_interactive or bool(group_obj.get("non_interactive"))
    if resolved_server:
        _ensure_databricks_server_auth(
            resolved_server,
            non_interactive=non_interactive or not _stdin_is_tty(),
        )

    from omnigent.host.service import (
        HostServiceError,
        enable_user_host_service,
        validate_user_host_service,
    )

    environment = _build_host_daemon_env(server_url=resolved_server)
    try:
        # Keep a running host if its replacement service cannot be defined.
        validate_user_host_service(resolved_server, environment=environment)
    except HostServiceError as exc:
        raise click.ClickException(str(exc)) from exc

    target = _normalize_daemon_target(resolved_server)
    record = _find_daemon_record(target)
    if record is not None:
        # Replacing the daemon kills its runners, so let running turns finish first.
        if not force and _daemon_owner_is_live(record):
            _wait_for_running_sessions(
                lambda: _count_running_daemon_sessions(record),
                force_hint="re-run with --force to replace the host now",
            )
        _record_daemon_stop_requested(record, reason="host_enable", force=False)
        _terminate_daemon(record, force=False)

    try:
        service = enable_user_host_service(resolved_server, environment=environment)
    except HostServiceError as exc:
        raise click.ClickException(str(exc)) from exc

    click.echo(f"Enabled the Omnigent host user service for {_host_display_url(target)}.")
    click.echo(f"Service definition: {_display_path(service.path)}")
    if service.log_path is not None:
        click.echo(f"Service output: {_display_path(service.log_path)}")


@host.command("disable")
def host_disable() -> None:
    """Stop and remove the current user's host system service."""
    from omnigent.host.service import HostServiceError, disable_user_host_service

    try:
        service = disable_user_host_service()
    except HostServiceError as exc:
        raise click.ClickException(str(exc)) from exc
    # Service managers stop with SIGTERM, which can leave the foreground
    # daemon's registry record behind after the process has exited.
    for record in _list_daemon_records():
        if not _pid_alive(record.pid):
            _delete_daemon_record(record)
    click.echo("Disabled the Omnigent host user service.")
    click.echo(f"Removed service definition: {_display_path(service.path)}")


# Top-level lifecycle commands pass through wrappers that validate host subcommands.
@cli.command("host-service-entry", hidden=True)
@click.option("--server", default=None, help="Remote Omnigent server URL.")
@click.option("--local", is_flag=True, default=False, help="Run a local Omnigent server.")
def host_service_entry(server: str | None, local: bool) -> None:
    """Run the host under a service manager that launches it through a CLI wrapper.

    :param server: Remote Omnigent server URL; ``None`` with ``--local``.
    :param local: Run a local Omnigent server instead of a remote one.
    """
    if local == (server is not None):
        raise click.UsageError("Pass exactly one of --server or --local.")
    from omnigent.host.service_entry import run

    raise SystemExit(run(server or ""))


@host.command("status")
@click.option("--server", default=None, help="Inspect only this server target.")
@click.option("--all", "all_targets", is_flag=True, help="Inspect all known daemon targets.")
@click.option("--sessions", is_flag=True, help="Include session table.")
@click.option("--json", "json_output", is_flag=True, help="Emit JSON.")
@click.pass_context
def host_status(
    ctx: click.Context,
    server: str | None,
    all_targets: bool,
    sessions: bool,
    json_output: bool,
) -> None:
    """
    Inspect host daemon, runner, and session status.

    :param ctx: Click context carrying group-level options.
    :param server: Optional server target to inspect, e.g.
        ``"https://example.databricksapps.com"``.
    :param all_targets: Whether to inspect every known daemon target.
    :param sessions: Whether to include the session table.
    :param json_output: Whether to emit machine-readable JSON.
    """
    if server is None:
        server = _host_group_option(ctx, "server")
    records = _selected_daemon_records(server=server, all_targets=all_targets, default_all=True)
    resolved = _resolve_host_server(server) if server is not None and not all_targets else None
    requested_target = _normalize_daemon_target(resolved) if resolved else None

    # Build payloads in parallel so HTTP calls to independent servers overlap.
    # Dead-process records skip the network entirely (see _add_daemon_host_status),
    # but live ones each take a full auth-resolution + round-trip — parallelising
    # them saves wall time proportional to the number of live daemons.
    def _build(record: _HostDaemonRecord) -> _HostPayload:
        payload = _daemon_status_payload(
            record,
            include_sessions=sessions,
            connected_sessions_only=True,
        )
        if (
            requested_target is not None
            and record.mode == "server"
            and _normalize_daemon_target(record.target) != requested_target
        ):
            # Selected by workspace: the daemon serves --server's workspace via another URL.
            payload["same_workspace_as"] = _daemon_target_server_url(requested_target)
        return payload

    with concurrent.futures.ThreadPoolExecutor() as pool:
        payloads = list(pool.map(_build, records))
    if json_output:
        click.echo(json.dumps({"daemons": payloads}, indent=2, sort_keys=True))
        return
    _echo_daemon_payloads(payloads)


def _stop_session_on_server(
    *,
    base_url: str,
    session_id: str,
) -> None:
    """
    Stop one Omnigent session via the server lifecycle event API.

    :param base_url: Omnigent server base URL, e.g.
        ``"https://example.databricksapps.com"``.
    :param session_id: Session id, e.g. ``"conv_abc123"``.
    :raises click.ClickException: If the server rejects the stop event.
    """
    from omnigent.harnesses.claude_native.bridge import url_component

    # This is a standalone CLI process with an empty session→host map, so read
    # the session's host from its record first: the stop_session event is a
    # server→runner forward and must reach the replica holding the runner's
    # tunnel. The metadata GET itself is host-agnostic (served from any replica).
    host_id: str | None = None
    info = _host_http_json(
        base_url=base_url,
        method="GET",
        path=f"/v1/sessions/{url_component(session_id)}",
    )
    if info.status_code == 200 and isinstance(info.body, dict):
        host_value = info.body.get("host_id")
        if isinstance(host_value, str) and host_value:
            host_id = host_value

    result = _host_http_json(
        base_url=base_url,
        method="POST",
        path=f"/v1/sessions/{url_component(session_id)}/events",
        json_body={"type": "stop_session", "data": {}},
        host_id=host_id,
    )
    if result.status_code == 0:
        raise click.ClickException(
            f"Failed to stop session {session_id!r}: {_host_error_text(result.body)}"
        )
    if result.status_code >= 400:
        raise click.ClickException(
            f"Failed to stop session {session_id!r} ({result.status_code}): "
            f"{_host_error_text(result.body)}"
        )


def _stop_daemon_sessions(
    record: _HostDaemonRecord,
) -> int:
    """
    Stop active sessions owned by a daemon before terminating it.

    :param record: Daemon record whose host-bound sessions should stop.
    :returns: Number of sessions successfully stopped.
    :raises click.ClickException: If session listing or any stop fails.
    """
    result = _sessions_for_daemon(record, include_sub_agents=True)
    if result.error is not None:
        if result.unreachable:
            # A dead server holds no reachable sessions to stop; failing here
            # would strand the daemon and its record until the user discovers
            # --force. Degrade to a daemon-only stop instead.
            click.echo(
                f"{_host_display_url(record.target)}: server is unreachable; "
                f"skipping session stop: {result.error}",
                err=True,
            )
            return 0
        raise click.ClickException(
            f"{_host_display_url(record.target)}: {result.error} — retry with --force to stop the "
            f"daemon anyway, or --daemon-only to skip the session stop entirely."
        )
    if result.base_url is None:
        return 0
    session_ids = [
        session_id
        for session in result.sessions
        if isinstance((session_id := session.get("id")), str)
        and session_id
        and session.get("status") in _HOST_SESSION_ACTIVE_STATUSES
    ]
    if not session_ids:
        return 0

    total = len(session_ids)
    click.echo(f"Stopping {total} active session(s)...")
    failures: list[str] = []
    stopped = 0
    max_workers = min(total, _HOST_SESSION_STOP_MAX_WORKERS)
    with concurrent.futures.ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = {
            pool.submit(
                _stop_session_on_server,
                base_url=result.base_url,
                session_id=session_id,
            ): session_id
            for session_id in session_ids
        }
        for completed, future in enumerate(concurrent.futures.as_completed(futures), start=1):
            session_id = futures[future]
            try:
                future.result()
            except click.ClickException as exc:
                failures.append(str(exc))
                click.echo(f"Failed session {session_id} ({completed}/{total}): {exc}", err=True)
            else:
                stopped += 1
                click.echo(f"Stopped session {session_id} ({completed}/{total}).")

    if failures:
        summary = f"Failed to stop {len(failures)} of {total} active session(s)"
        raise click.ClickException(
            f"{summary}; daemon left running. "
            "Retry, or use --force to stop the daemon immediately."
        )
    return stopped


# `_signal_daemon_pid` outcomes.
_SIGNAL_DELIVERED = "delivered"  # the signal reached the process
_SIGNAL_GONE = "gone"  # the process had already exited — nothing to kill
_SIGNAL_FOREIGN = "foreign"  # owned by another user (EPERM) — cannot signal it

# `_terminate_daemon` outcomes, so `host stop` reports what actually happened
# instead of claiming a stop it did not perform.
_STOP_TERMINATED = "terminated"  # a daemon we own was signalled (or already gone)
_STOP_DROPPED_STALE = "dropped_stale"  # dead / recycled pid — record dropped
_STOP_DROPPED_FOREIGN = "dropped_foreign"  # owned by another user — record dropped


def _signal_daemon_pid(record: _HostDaemonRecord, sig: int) -> str:
    """
    Signal a daemon's recorded PID, tolerating a stale foreign entry.

    A daemon registry record can outlive the process it names. The recorded
    PID may since have been reused by an unrelated process — often owned by
    another user — or the real daemon may have been started under a different
    account (e.g. ``sudo``). In both cases the PID is no longer this user's
    daemon and must not be killed.

    ``os.kill`` raises ``PermissionError`` (EPERM) when the caller lacks
    permission to signal the target — which, since we only ever signal our
    own daemons, means the record is stale and points at someone else's
    process. ``_pid_alive`` reports such a PID as alive (``psutil`` maps the
    same permission failure to ``AccessDenied``), so without this guard
    ``_terminate_daemon`` would fall through to ``os.kill`` and crash on the
    unsuppressed EPERM — ``--force`` included, since it dies before the
    SIGKILL path. Log a warning and treat the record as stale instead.

    :param record: Daemon record whose PID should be signalled.
    :param sig: Signal number to send, e.g. ``signal.SIGTERM``.
    :returns: :data:`_SIGNAL_DELIVERED` when the signal reached the process,
        :data:`_SIGNAL_GONE` when the process had already exited, or
        :data:`_SIGNAL_FOREIGN` when the PID is owned by another user (EPERM)
        and cannot be signalled from this account.
    """
    try:
        os.kill(record.pid, sig)
    except ProcessLookupError:
        # The process exited between the liveness check and the signal —
        # nothing left to kill, so the record is stale.
        return _SIGNAL_GONE
    except PermissionError:
        # Not our daemon: the record points at another user's process (PID
        # reuse, or a daemon started under a different account). Drop the
        # stale record and warn rather than crashing the CLI on the EPERM.
        click.echo(
            f"Skipping stale daemon record for {_host_display_url(record.target)!r}: pid "
            f"{record.pid} is owned by another user and is not this daemon.",
            err=True,
        )
        return _SIGNAL_FOREIGN
    return _SIGNAL_DELIVERED


def _record_daemon_stop_requested(record: _HostDaemonRecord, *, reason: str, force: bool) -> None:
    """
    Log which command is about to signal a live host daemon, and why.

    A host exit by SIGTERM names no sender, so this row is the only record of
    a CLI teardown. Sent through the debug-log sink, which flushes at exit.

    :param record: Daemon record about to be signalled.
    :param reason: Short cause, e.g. ``"host_stop"`` or ``"host tunnel is offline"``.
    :param force: Whether the stop escalates to SIGKILL after the grace period.
    """
    from omnigent.debug_logging import attach_debug_log_sink, debug_event
    from omnigent.diagnostics import redact_url

    if not _pid_is_recorded_daemon(record):
        return
    logger = logging.getLogger("omnigent.host.daemon_stop")
    logger.setLevel(logging.INFO)
    attach_debug_log_sink([logger], source="cli", level=logging.INFO)
    logger.info(
        "host daemon stop requested: %s",
        reason,
        extra=debug_event(
            "host_daemon_stop_requested",
            reason=reason,
            force=force,
            daemon_pid=record.pid,
            daemon_mode=record.mode,
            daemon_target=redact_url(record.target),
            daemon_uptime_s=round(max(0.0, time.time() - record.started_at), 1),
            cli_pid=os.getpid(),
        ),
    )


def _terminate_daemon(record: _HostDaemonRecord, *, force: bool) -> str:
    """
    Terminate one local daemon process.

    :param record: Daemon record whose process should terminate.
    :param force: Send SIGKILL after the SIGTERM grace period.
    :returns: :data:`_STOP_TERMINATED` when a daemon we own was stopped (or had
        already exited), :data:`_STOP_DROPPED_STALE` when only a dead/recycled
        record was dropped, or :data:`_STOP_DROPPED_FOREIGN` when the record
        named another user's process that we could not signal.
    :raises click.ClickException: If the process stays alive.
    """
    if not _pid_is_recorded_daemon(record):
        # Dead, or alive with a recycled pid (often another user's system
        # daemon) — never signal it; the record is stale, so drop it.
        if _pid_alive(record.pid):
            click.echo(
                f"Skipping stale daemon record for {_host_display_url(record.target)!r}: "
                f"{_describe_pid(record.pid)} is not this daemon (pid recycled).",
                err=True,
            )
        _delete_daemon_record(record)
        return _STOP_DROPPED_STALE
    outcome = _signal_daemon_pid(record, signal.SIGTERM)
    if outcome == _SIGNAL_FOREIGN:
        _delete_daemon_record(record)
        return _STOP_DROPPED_FOREIGN
    if outcome == _SIGNAL_GONE:
        _delete_daemon_record(record)
        return _STOP_TERMINATED
    deadline = time.monotonic() + _HOST_DAEMON_STOP_GRACE_S
    while time.monotonic() < deadline:
        if not _pid_alive(record.pid):
            _delete_daemon_record(record)
            return _STOP_TERMINATED
        time.sleep(0.1)
    if force:
        outcome = _signal_daemon_pid(record, getattr(signal, "SIGKILL", signal.SIGTERM))
        if outcome == _SIGNAL_FOREIGN:
            _delete_daemon_record(record)
            return _STOP_DROPPED_FOREIGN
        if outcome == _SIGNAL_GONE:
            _delete_daemon_record(record)
            return _STOP_TERMINATED
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline:
            if not _pid_alive(record.pid):
                _delete_daemon_record(record)
                return _STOP_TERMINATED
            time.sleep(0.1)
    raise click.ClickException(
        f"Daemon {record.pid} for {_host_display_url(record.target)!r} did not exit; "
        "retry with --force."
    )


@host.command("stop")
@click.option("--server", default=None, help="Stop only this server target.")
@click.option("--all", "all_targets", is_flag=True, help="Stop all known daemon targets.")
@click.option(
    "--daemon-only",
    is_flag=True,
    help="Terminate daemon processes without first stopping sessions.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Skip session draining and use SIGKILL if needed.",
)
@click.pass_context
def host_stop(
    ctx: click.Context,
    server: str | None,
    all_targets: bool,
    daemon_only: bool,
    force: bool,
) -> None:
    """
    Stop host daemon sessions, then stop daemon processes.

    :param ctx: Click context carrying group-level options.
    :param server: Optional server target to stop, e.g.
        ``"https://example.databricksapps.com"``.
    :param all_targets: Whether to stop every known daemon target.
    :param daemon_only: Skip server-side session stop calls when ``True``.
    :param force: Skip session draining and use SIGKILL if needed.
    """
    if server is None:
        server = _host_group_option(ctx, "server")
    records = _selected_daemon_records(server=server, all_targets=all_targets, default_all=False)
    if not records:
        click.echo("No matching host daemon found.")
        return
    stopped_local_daemon = False
    for record in records:
        stopped = 0
        if not daemon_only and not force:
            stopped = _stop_daemon_sessions(record)
        _record_daemon_stop_requested(record, reason="host_stop", force=force)
        outcome = _terminate_daemon(record, force=force)
        target = _host_display_url(record.target)
        if outcome == _STOP_DROPPED_FOREIGN:
            click.echo(
                f"Cleared the registry record for {target} — pid={record.pid} is owned "
                f"by another user and could not be stopped from this account; "
                f"sessions_stopped={stopped}."
            )
        elif outcome == _STOP_DROPPED_STALE:
            click.echo(
                f"Cleared a stale registry record for {target} — pid={record.pid} was "
                f"not a live daemon; sessions_stopped={stopped}."
            )
        else:
            click.echo(f"Stopped {target} daemon pid={record.pid}; sessions_stopped={stopped}.")
        if record.target == _LOCAL_DAEMON_MARKER and outcome != _STOP_DROPPED_FOREIGN:
            stopped_local_daemon = True
    if stopped_local_daemon:
        # `host stop` only stops hosting; the local server keeps running (so its
        # web UI / history survive). Point users at the full stop so a wedged
        # server doesn't look like it survived a restart.
        click.echo(
            "This stops hosting only — the local Omnigent server (web UI / history) "
            f"stays up. Run `{cli_invocation()} stop` to stop it too."
        )


@host.command("stop-session")
@click.argument("session_ids", nargs=-1, required=True)
@click.option("--server", default=None, help="Server that owns the sessions.")
@click.option("--force", is_flag=True, help="Continue after individual stop failures.")
@click.pass_context
def host_stop_session(
    ctx: click.Context,
    session_ids: Sequence[str],
    server: str | None,
    force: bool,
) -> None:
    """
    Stop specific sessions without stopping a daemon.

    :param ctx: Click context carrying group-level options.
    :param session_ids: Session ids to stop, e.g.
        ``["conv_abc123", "conv_def456"]``.
    :param server: Omnigent server URL that owns the sessions, e.g.
        ``"https://example.databricksapps.com"``. ``None`` falls back
        to config/local discovery.
    :param force: Continue after individual stop failures.
    """
    resolved_server = _host_session_server(ctx, server)
    for session_id in session_ids:
        try:
            _stop_session_on_server(
                base_url=resolved_server,
                session_id=session_id,
            )
        except click.ClickException:
            if not force:
                raise
            click.echo(f"Failed to stop session {session_id!r}.", err=True)
            continue
        click.echo(f"Stopped session {session_id}.")


def _host_session_server(ctx: click.Context, server: str | None) -> str:
    """
    Resolve the server that owns the sessions a ``host`` subcommand acts on.

    Order: the subcommand's ``--server``, the ``host`` group's ``--server``,
    config, then an already-running local server. Never starts a server.

    :param ctx: Click context carrying group-level options.
    :param server: The subcommand's ``--server`` value, or ``None``.
    :returns: Server base URL, e.g. ``"https://omnigent.example.com"``.
    :raises click.ClickException: If no server is configured or reachable.
    """
    if server is None:
        server = _host_group_option(ctx, "server")
    resolved = _resolve_host_server(server) or local_server_url_if_healthy()
    if resolved is None:
        raise click.ClickException(
            "No server was supplied and no local Omnigent server is reachable."
        )
    return resolved


@host.command("attach")
@click.argument("session_id")
@click.option(
    "--workspace",
    required=True,
    help="Directory to run the session in. With --host, an absolute path on that host.",
)
@click.option(
    "--host",
    "host_id",
    default=None,
    metavar="HOST_ID",
    help="Host to run the session on. Defaults to this machine's host.",
)
@click.option("--server", default=None, help="Server that owns the session.")
@click.pass_context
def host_attach(
    ctx: click.Context,
    session_id: str,
    workspace: str,
    host_id: str | None,
    server: str | None,
) -> None:
    """
    Start a runner for a session that has none, on an online host.

    The command line for "Resume on a machine" in the web UI: it binds an
    imported or otherwise unbound session to the host and asks it to launch
    a runner, as the picker does. The first message waits for that runner.
    A session that already has a runner is refused: once its host is
    online, sending it a message resumes it there.

    \b
    Examples:
      omnigent host attach conv_abc123 --workspace ~/proj
      omnigent host attach conv_abc123 --workspace /srv/proj --host host_def456

    \f
    :param ctx: Click context carrying group-level options.
    :param session_id: Session to run, e.g. ``"conv_abc123"``.
    :param workspace: Directory the runner starts in, e.g. ``"/Users/me/proj"``.
    :param host_id: Host to run on, e.g. ``"host_def456"``. ``None`` uses this
        machine's host.
    :param server: Omnigent server URL that owns the session. ``None`` falls
        back to the ``host`` group option, config, then a running local server.
    """
    import asyncio
    from pathlib import PurePosixPath, PureWindowsPath

    import httpx

    from omnigent.chat import _remote_headers, _server_auth, _unparseable_proxy_env_error
    from omnigent.host.daemon_launch import (
        error_text,
        launch_or_reuse_daemon_runner,
        open_daemon_client,
    )
    from omnigent.host.identity import load_host_identity_if_present
    from omnigent.native.native_terminal import url_component
    from omnigent.util.server_url import display_server_url

    if host_id is None:
        identity = load_host_identity_if_present(_effective_global_config_path())
        if identity is None:
            raise click.ClickException(
                "This machine is not a host. Pass --host HOST_ID, or run "
                f"`{cli_invocation()} host` here first."
            )
        target_host = identity.host_id
        workspace = str(Path(workspace).expanduser().resolve())
    elif PurePosixPath(workspace).is_absolute() or PureWindowsPath(workspace).is_absolute():
        # The path lives on the other host, so check its form without resolving it here.
        target_host = host_id
    else:
        raise click.UsageError("--workspace must be an absolute path on the --host host.")

    base_url = _host_session_server(ctx, server).rstrip("/")

    launch_started = False

    async def _attach() -> str:
        # The same client setup as chat: the auth re-sends a request unkeyed after a
        # wrong_replica miss, and finite timeouts keep a silent server from hanging.
        async with open_daemon_client(
            base_url,
            _remote_headers(server_url=base_url, host_id=None),
            target_host,
            auth=_server_auth(server_url=base_url),
            timeout=httpx.Timeout(30.0, read=120.0),
        ) as client:
            # Only runner_id is needed, so skip the items, liveness and usage reads.
            resp = await client.get(
                f"/v1/sessions/{url_component(session_id)}",
                params={
                    "include_items": "false",
                    "include_liveness": "false",
                    "include_live_status": "false",
                    "include_usage": "false",
                },
            )
            if resp.status_code != 200:
                raise click.ClickException(
                    f"Couldn't read session {session_id!r} ({resp.status_code}): "
                    f"{error_text(resp)}"
                )
            try:
                snapshot = resp.json()
            except ValueError:
                snapshot = None
            if not isinstance(snapshot, dict):
                raise click.ClickException(
                    f"{display_server_url(base_url)} sent an unexpected reply for session "
                    f"{session_id!r}. Check that --server points at an Omnigent server."
                )
            existing = snapshot.get("runner_id")
            if existing:
                # Its runner may be live on a replica this client can't see, or be
                # shared with a parent or source session, so never replace it.
                raise click.ClickException(
                    f"Session {session_id!r} already has a runner ({existing}). Once its "
                    "host is online, sending it a message resumes it there."
                )
            nonlocal launch_started
            launch_started = True
            # fresh=True: the session has no runner, so the helper only launches.
            return await launch_or_reuse_daemon_runner(
                client,
                host_id=target_host,
                session_id=session_id,
                workspace=workspace,
                fresh=True,
            )

    try:
        runner_id = asyncio.run(_attach())
    except httpx.InvalidURL as exc:
        # Raised while building the client when a proxy env var can't be parsed.
        raise _unparseable_proxy_env_error(base_url, exc) from exc
    except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError) as exc:
        # No connection was made, so nothing reached the server.
        raise click.ClickException(
            f"Couldn't reach a server at {display_server_url(base_url)}: {exc}"
        ) from exc
    except httpx.TransportError as exc:
        if not launch_started:
            raise click.ClickException(
                f"Lost the connection to {display_server_url(base_url)} ({exc!r}) before "
                "anything was launched; try again."
            ) from exc
        # The launch request may have reached the server.
        raise click.ClickException(
            f"Lost the connection to {display_server_url(base_url)} ({exc!r}); the session "
            "may already be running. Check it before attaching again."
        ) from exc
    click.echo(f"Runner {runner_id} is launching for session {session_id}.")


@host.command("reset-id")
@click.option("--yes", is_flag=True, help="Skip the confirmation prompt.")
def host_reset_id(yes: bool) -> None:
    """
    Mint a fresh host id for this machine.

    The recovery path for ``HTTP 409: this machine is already registered
    to a different account``: the server keys host registrations by the
    persisted host id, so once another identity owns it, this machine
    cannot re-register under yours. Resetting the id lets the next
    ``omnigent host`` register as a brand-new host under the identity you
    are signed in as. The host name and other config are preserved.

    :param yes: When ``True``, skip the confirmation prompt.
    """
    from omnigent.host.identity import (
        HOST_ID_ENV_VAR,
        HOST_NAME_ENV_VAR,
        host_identity_env_override_active,
        reset_host_id,
    )

    # With OMNIGENT_HOST_ID / OMNIGENT_HOST_NAME set, the host takes its
    # identity from the environment, not config.yaml (both set → env identity
    # used; only one set → startup errors). Either way resetting the id in the
    # file will not change the machine's identity, so refuse and point at the
    # env vars rather than let a config write mislead the user.
    if host_identity_env_override_active():
        raise click.ClickException(
            f"This machine's host identity is controlled by the {HOST_ID_ENV_VAR} / "
            f"{HOST_NAME_ENV_VAR} environment variable(s), so resetting the id in the "
            "config file will not change it. This is normally a server-managed "
            f"sandbox host, whose identity the server owns. Unset {HOST_ID_ENV_VAR} "
            f"and {HOST_NAME_ENV_VAR} first if you need to reset the persisted id."
        )

    running = [record for record in _list_daemon_records() if _pid_alive(record.pid)]
    if running:
        raise click.ClickException(
            "A host daemon is running; stop it first with "
            f"`{cli_invocation()} host stop --all`, then re-run "
            f"`{cli_invocation()} host reset-id`."
        )
    if not yes:
        click.confirm(
            "Mint a fresh host id? Servers will see this machine as a new "
            "host; the registration owned by the previous id is left behind "
            "for an administrator to clean up",
            abort=True,
        )
    old_host_id, new_host_id = reset_host_id()
    if old_host_id is None:
        click.echo(f"No previous host id was persisted; created {new_host_id}.")
    else:
        click.echo(f"Host id reset: {old_host_id} -> {new_host_id}.")
    click.echo(f"Run `{cli_invocation()} host` to register this machine under the new id.")


@cli.command(hidden=True)
def version() -> None:
    """Print the installed Omnigent version."""
    from omnigent.update_check import format_version

    print(format_version())


def _parse_config_settings(
    settings: tuple[str, ...],
    *,
    resolve_paths: bool = False,
) -> dict[str, object]:
    """
    Parse and validate ``KEY=VALUE`` pairs from the ``config`` command.

    Raises :class:`click.ClickException` for malformed items or unknown keys.

    :param settings: Raw ``KEY=VALUE`` strings, e.g.
        ``("default_agent=examples/hello.yaml", "model=gpt-5.4-mini")``.
    :param resolve_paths: When ``True``, resolve relative ``default_agent``
        paths to absolute so the config works regardless of working directory.
        Set for ``--global`` writes; leave ``False`` for project-local writes
        where the path is intentionally relative to the project root.
    :returns: Validated mapping of config key → value, e.g.
        ``{"agent": "examples/hello.yaml", "model": "gpt-5.4-mini"}``.
    """
    parsed: dict[str, object] = {}
    for item in settings:
        if "=" not in item:
            raise click.ClickException(
                f"Expected KEY=VALUE, got: {item!r}. "
                "Example: omnigent config set --global default_agent=myagent.yaml"
            )
        key, _, value = item.partition("=")
        if key not in _GLOBAL_CONFIG_KEYS:
            raise click.ClickException(
                f"Unknown config key {key!r}. "
                f"Supported keys: {', '.join(sorted(_GLOBAL_CONFIG_KEYS))}"
            )
        # Resolve ``default_agent`` to an absolute path so ``omnigent`` works from
        # any working directory, not just the directory where config was set.
        if (
            resolve_paths
            and key == "default_agent"
            and not value.startswith(("http://", "https://"))
        ):
            value = str(Path(value).resolve())
        if key in _BOOLEAN_CONFIG_KEYS:
            parsed[key] = _parse_config_bool(key, value)
        else:
            parsed[key] = value
    return parsed


def _harness_deep_merge_keys(
    parsed: dict[str, object],
) -> tuple[str, ...]:
    """Rewrite a ``harness=<id>`` setting for deep-merge into the harness mapping.

    ``config set harness=claude-sdk`` should set the default without dropping
    any existing per-harness overrides (``harness.codex.command``, etc.). So
    the scalar value is rewritten to ``{"default": <id>}`` and ``("harness",)``
    is returned so the save function deep-merges it one level into the existing
    ``harness`` mapping. A non-scalar ``harness`` value (already a mapping from
    a future structured setter) is left untouched.

    :param parsed: The ``KEY=VALUE`` mapping from :func:`_parse_config_settings`,
        mutated in place when it contains a scalar ``harness`` value.
    :returns: ``("harness",)`` when *parsed* has a ``harness`` entry, else
        ``()`` so no deep-merge is requested.
    """
    value = parsed.get("harness")
    if isinstance(value, str):
        parsed["harness"] = {"default": value}
    if "harness" in parsed:
        return ("harness",)
    return ()


def _validate_config_set_scope(settings: Mapping[str, object], *, is_global: bool) -> None:
    """Reject project-local writes for user-owned server settings."""
    if is_global:
        return
    user_only = sorted(settings.keys() & _USER_LEVEL_ONLY_CONFIG_KEYS)
    if user_only:
        names = ", ".join(repr(key) for key in user_only)
        raise click.ClickException(
            f"Config key(s) {names} can only be set with --global because they "
            "are user-level settings."
        )


def _validate_unset_keys(unset_keys: tuple[str, ...]) -> list[str]:
    """
    Validate keys passed to ``--unset`` against ``_GLOBAL_CONFIG_KEYS``.

    Raises :class:`click.ClickException` for any unrecognised key.

    :param unset_keys: Keys to remove from global config, e.g.
        ``("server",)``.
    :returns: The same keys as a list, confirming they are all valid.
    """
    validated: list[str] = []
    for key in unset_keys:
        if key not in _GLOBAL_CONFIG_KEYS:
            raise click.ClickException(
                f"Unknown config key {key!r}. "
                f"Supported keys: {', '.join(sorted(_GLOBAL_CONFIG_KEYS))}"
            )
        validated.append(key)
    return validated


def _format_harness_for_display(
    value: object,
) -> tuple[str, list[str]]:
    """Render a ``harness`` config value for ``config list``.

    :param value: The raw ``harness`` config value — scalar string or mapping.
    :returns: ``(default_display, override_ids)`` where *default_display* is
        the string to show after ``harness=`` (``"(none)"`` when absent) and
        *override_ids* is the sorted list of per-harness override keys.
    """
    from omnigent.harness_startup_config import resolve_harness_config

    if isinstance(value, str):
        return value, []
    if isinstance(value, dict):
        default, overrides = resolve_harness_config({"harness": value})
        return default or "(none)", sorted(overrides)
    return str(value) if value is not None else "(none)", []


def _resolve_harness_startup_args(
    cfg: Mapping[str, object],
    harness: str,
    cli_args: tuple[str, ...],
) -> tuple[str, ...]:
    """Resolve the launch args for a native harness: config base + CLI args.

    Config ``harness.<canonical>.args`` form the base; the CLI pass-through
    *cli_args* append *after* so a per-invocation flag wins for last-wins CLIs.
    Returns a tuple suitable for the ``<name>_args`` param of
    ``run_<name>_native`` (persisted as ``terminal_launch_args``).

    :param cfg: Effective config dict.
    :param harness: A harness id (canonical or alias), e.g. ``"codex-native"``.
    :param cli_args: Explicit CLI pass-through args (may be empty).
    :returns: The combined arg tuple: config base + CLI pass-through.
    """
    from omnigent.harness_startup_config import resolve_harness_args

    return tuple(resolve_harness_args(harness, cli_args, cfg=cfg))


def _print_config_default_rows(
    cfg: dict[str, object],
) -> None:
    """Print one ``key=value`` row per config default, handling the ``harness`` key.

    The ``harness`` key may be a scalar (legacy) or a mapping with a ``default``
    plus per-harness overrides. Render it as ``harness=<default>`` and, when
    per-harness overrides are present, add a note line so they're visible without
    dumping the whole mapping. Every other key prints as ``key=value``.

    :param cfg: A config dict filtered to ``_GLOBAL_CONFIG_KEYS``.
    """
    for k, v in sorted(cfg.items()):
        if k == "harness":
            default, overrides = _format_harness_for_display(v)
            click.echo(f"  harness={default}")
            if overrides:
                click.echo(f"    # per-harness overrides: {', '.join(sorted(overrides))}")
        else:
            click.echo(f"  {k}={v}")


def _print_config_defaults() -> None:
    """Print the effective CLI defaults (user + project-level).

    The ``KEY=VALUE`` defaults from ``~/.omnigent/config.yaml`` (user) and
    ``.omnigent/config.yaml`` in the cwd (project defaults). Harness launch
    overrides are user-owned; project configuration can select the default.
    Used by ``omnigent config list``.

    :returns: None. Side effect: writes to stdout.
    """
    # Only user-facing defaults (the keys ``config set`` accepts).
    # Internal blocks (``providers``, ``host``, ``tui``) are omitted — the
    # ``providers`` block is shown in the credentials-by-harness section.
    global_cfg = {k: v for k, v in _load_global_config().items() if k in _GLOBAL_CONFIG_KEYS}
    raw_local_cfg = {k: v for k, v in _load_local_config().items() if k in _GLOBAL_CONFIG_KEYS}
    global_path = _effective_global_config_path()
    local_path = Path.cwd() / _LOCAL_CONFIG_RELPATH
    local_is_global = bool(raw_local_cfg) and local_path.resolve() == global_path.resolve()
    ignored_local_keys = (
        [] if local_is_global else sorted(raw_local_cfg.keys() & _USER_LEVEL_ONLY_CONFIG_KEYS)
    )
    ignored_harness_keys = [] if local_is_global else _ignored_project_harness_keys(raw_local_cfg)
    local_cfg = {
        k: v
        for k, v in raw_local_cfg.items()
        if local_is_global or k not in _USER_LEVEL_ONLY_CONFIG_KEYS
    }
    if not local_is_global:
        local_cfg = _merge_effective_config({}, local_cfg)
    if not global_cfg and not local_cfg and not ignored_local_keys and not ignored_harness_keys:
        click.echo(
            f"  (none set — `{cli_invocation()} config set key=value` for project,\n"
            f"   or `{cli_invocation()} config set --global key=value` for user-level)"
        )
        return
    # When the cwd IS the home directory, the project-level path
    # (``cwd/.omnigent/config.yaml``) resolves to the SAME file as the
    # user-level path (``~/.omnigent/config.yaml``). Dedup on the resolved
    # absolute path so the one file is shown once, not twice under two
    # spellings. ``resolve()`` collapses ``~`` and symlinks for the compare.
    if global_cfg:
        click.echo(f"  # {_display_config_path(global_path)}")
        _print_config_default_rows(global_cfg)
    if local_cfg and not local_is_global:
        click.echo(f"  # {local_path}")
        _print_config_default_rows(local_cfg)
    if ignored_local_keys:
        if not local_cfg:
            click.echo(f"  # {local_path}")
        click.echo(
            "  # ignored user-level-only setting(s): "
            f"{', '.join(ignored_local_keys)} (set with --global)"
        )
    if ignored_harness_keys:
        click.echo(
            f"  # ignored project harness launch overrides: {', '.join(ignored_harness_keys)} "
            f"(move to {_display_config_path(global_path)})"
        )


class _ConfigGroup(click.Group):
    """``config`` group that nudges the pre-split flat form to the subcommands.

    Before the noun-verb split, ``config`` took a positional ``KEY=VALUE``
    plus ``--list`` / ``--unset`` / ``--global`` flags. Those now live under
    ``config set`` / ``config list`` / ``config unset``. Click's default
    error for the old form is opaque (``No such command 'x=y'`` / ``No such
    option: --list``), so this intercepts the legacy first token and raises
    a hint pointing at the new command instead.
    """

    @staticmethod
    def _legacy_hint(first: str) -> str | None:
        """Return a migration hint for a legacy first token, else ``None``.

        :param first: The first CLI token after ``config``, e.g.
            ``"--list"`` or ``"model=gpt-5.4-mini"``.
        :returns: A hint string for a recognized legacy form, else ``None``.
        """
        if first == "--list":
            return f"`config --list` is now `{cli_invocation()} config list`."
        if first == "--unset":
            return f"`config --unset KEY` is now `{cli_invocation()} config unset KEY`."
        if first == "--global":
            return (
                "`--global` now goes on the subcommand — "
                f"`{cli_invocation()} config set --global KEY=VALUE` or "
                f"`{cli_invocation()} config unset --global KEY`."
            )
        if "=" in first and not first.startswith("-"):
            return f"setting defaults is now `{cli_invocation()} config set {first}`."
        return None

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        """Intercept the legacy flat form before normal group parsing.

        :param ctx: The click context.
        :param args: Raw argument tokens after ``config``.
        :returns: The remaining args from the base parser (for valid forms).
        :raises click.UsageError: When the first token is a legacy form, with
            a hint pointing at the new ``config set`` / ``list`` / ``unset``.
        """
        # Only the FIRST token is inspected: a known subcommand (set/list/
        # unset) parses normally — so ``config set default_agent=x`` is not
        # mistaken for the legacy ``config default_agent=x``.
        if args and args[0] not in self.commands:
            hint = self._legacy_hint(args[0])
            if hint is not None:
                raise click.UsageError(hint)
        return super().parse_args(ctx, args)


# ── Integrations (Slack, …) ───────────────────────────────────────────

# Slack socket-mode bot: a separate `omnigent-slack` package (heavy deps —
# slack_bolt/aiohttp — kept out of the core CLI install). The CLI launches it
# as a subprocess and never imports it.
_SLACK_PACKAGE = "omnigent_slack"
_SLACK_INSTALL_HINT = (
    "The Slack integration (omnigent-slack) isn't installed in this "
    "environment. Install it alongside omnigent with the `slack` extra:\n"
    '  uv pip install "omnigent[slack]"\n'
    "or, from a source checkout:\n"
    "  uv sync --extra slack"
)


def _slack_installed() -> bool:
    """Whether the ``omnigent_slack`` package is importable (not imported)."""
    import importlib.util

    return importlib.util.find_spec(_SLACK_PACKAGE) is not None


def _slack_argv() -> list[str]:
    """Argv that runs the Slack bot in the current interpreter."""
    return [sys.executable, "-P", "-m", _SLACK_PACKAGE]


def _integration_state_dir() -> Path:
    """Runtime dir for integration daemon records (honors OMNIGENT_DATA_DIR)."""
    from omnigent.host.local_server import _local_data_dir

    return _local_data_dir()


def _slack_daemon() -> IntegrationDaemon:
    return IntegrationDaemon("slack", _integration_state_dir())


@cli.group("integration", invoke_without_command=True)
@click.pass_context
def integration(ctx: click.Context) -> None:
    """Run and manage Omnigent chat integrations.

    \b
    Available integrations:
      slack   The @omnigent Slack socket-mode bot.

    Run ``omni integration slack`` to start the Slack bot in the foreground,
    or ``omni integration slack --background`` to run it in the background.
    """
    if ctx.invoked_subcommand is None:
        click.echo(ctx.get_help())


@integration.group("slack", invoke_without_command=True)
@click.option(
    "--background",
    "background",
    is_flag=True,
    default=False,
    help=(
        "Spawn the Slack bot as a detached background daemon (returning "
        "immediately) instead of running it in the foreground. Reuses a "
        "healthy background daemon if one is already up."
    ),
)
@click.pass_context
def slack(ctx: click.Context, background: bool) -> None:
    """Run the @omnigent Slack socket-mode bot.

    \b
    Bare invocation runs in the FOREGROUND (Ctrl-C to stop):
      omni integration slack
    Pass --background to spawn it as a detached daemon instead:
      omni integration slack --background   # spawn detached, return immediately
    Manage that background daemon with the subcommands:
      omni integration slack status   # is it running?
      omni integration slack stop     # terminate the daemon
      omni integration slack logs     # where the daemon logs (-f to tail)

    Config (Slack tokens, OMNIGENT_SERVER_URL, …) comes from environment
    variables — the bot does not read a .env file itself (matching
    ``omni server``). Export them, or launch under a tool that injects a .env
    (e.g. ``uv run --env-file .env``). See integrations/slack/.env.example for
    the full set; a missing required var prints a friendly error and exits.

    :param background: When True, spawn the detached background daemon (the
        former ``slack start`` behavior) instead of running in the foreground.
    """
    if ctx.invoked_subcommand is not None:
        # A subcommand (stop/status/logs) handles this invocation.
        return
    if not _slack_installed():
        raise click.ClickException(_SLACK_INSTALL_HINT)

    if background:
        # `omni integration slack --background` replaces the removed `start`
        # subcommand: spawn (or reuse) the detached daemon and return.
        _start_slack_background()
        return

    # A background daemon already holds the Slack socket; a second foreground
    # bot would contend on the same connection. Refuse rather than double-run.
    existing = _slack_daemon().running_record()
    if existing is not None:
        raise click.ClickException(
            f"A background Slack bot is already running (pid {existing.pid}). "
            f"Stop it first with `{cli_invocation(name='omni')} integration slack stop`, "
            f"or view it with `{cli_invocation(name='omni')} integration slack status`."
        )
    # Foreground: inherit stdio, block until the bot exits (Ctrl-C). Config
    # comes from the inherited environment only (no .env loading — matches
    # `omni server`), so the child inherits our cwd; nothing to special-case.
    click.echo("Starting the Omnigent Slack bot (foreground). Press Ctrl-C to stop.")
    result = subprocess.run(_slack_argv(), env=os.environ.copy(), check=False)
    raise SystemExit(result.returncode)


def _start_slack_background() -> None:
    """Spawn (or reuse) the detached background Slack daemon and report it.

    The background counterpart to the foreground bare ``omni integration
    slack``, invoked by the ``--background`` flag (the former ``start``
    subcommand).
    """
    daemon = _slack_daemon()
    existing = daemon.running_record()
    if existing is not None:
        click.echo(f"Slack bot already running (pid {existing.pid}).")
        click.echo(f"Logs: {_display_path(Path(existing.log_path))}")
        return
    record = daemon.start(_slack_argv(), os.environ.copy())
    # A detached daemon that dies on startup (missing tokens, bad server URL)
    # leaves nothing on the terminal — confirm it survives a short grace and
    # surface the log tail if it didn't, instead of falsely reporting success.
    if not daemon.confirm_alive(record, grace_seconds=2.0):
        tail = daemon.read_log_tail()
        message = "The Slack bot exited immediately after starting."
        if tail:
            message += f"\nLast log lines:\n{tail}"
        message += f"\nFull log: {_display_path(Path(record.log_path))}"
        raise click.ClickException(message)
    click.echo(f"Started the Omnigent Slack bot in the background (pid {record.pid}).")
    click.echo(f"Logs: {_display_path(Path(record.log_path))}")
    click.echo("Stop it with: omni integration slack stop")


@slack.command("status")
def slack_status() -> None:
    """Show whether the background Slack daemon is running."""
    record = _slack_daemon().running_record()
    if record is None:
        click.echo("Slack bot: not running.")
        return
    started = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(record.started_at))
    click.echo(f"Slack bot: running (pid {record.pid}, since {started}).")
    click.echo(f"Logs: {_display_path(Path(record.log_path))}")


@slack.command("stop")
def slack_stop() -> None:
    """Stop the background Slack daemon."""
    record = _slack_daemon().stop()
    if record is None:
        click.echo("Slack bot: not running.")
        return
    click.echo(f"Stopped the Omnigent Slack bot (pid {record.pid}).")


@slack.command("logs")
@click.option("-f", "--follow", is_flag=True, help="Follow the log (like tail -f).")
def slack_logs(follow: bool) -> None:
    """Print the background Slack daemon's log path (or tail it)."""
    record = _slack_daemon().read_record()
    if record is None:
        click.echo("No Slack daemon has been started yet.")
        return
    log_path = Path(record.log_path)
    if not follow:
        click.echo(str(log_path))
        return
    if not log_path.exists():
        raise click.ClickException(f"Log file not found: {log_path}")
    # Delegate to `tail -f` for a portable follow without reimplementing it.
    try:
        subprocess.run(["tail", "-f", str(log_path)], check=False)
    except FileNotFoundError as exc:
        raise click.ClickException(
            f"`tail` not available to follow the log. Log file: {log_path}"
        ) from exc


@cli.group("config", cls=_ConfigGroup)
def config_grp() -> None:
    """Get, set, and view Omnigent defaults and credentials.

    Defaults (auto_open_conversation, default_agent, harness, model,
    server) are used by ``omnigent run``. Project-level config
    (``.omnigent/config.yaml`` in the cwd, like ``.git/config``) overrides
    user-level config (``~/.omnigent/config.yaml``, like ``~/.gitconfig``).

    \b
    Subcommands:
      list    Show the effective defaults + configured credentials (by harness).
      server  Print the configured server, else the local one already running.
      set     Set one or more defaults (KEY=VALUE).
      unset   Remove one or more defaults.
    """


config_grp.add_command(_configuration_cloud)


@config_grp.command("list")
def config_list() -> None:
    """List the effective defaults and configured credentials.

    Prints the defaults (user + project), then the configured model
    credentials grouped by harness with each harness's default marked — the
    merged view of everything ``omnigent run`` will use (including
    ambient-detected credentials).

    :returns: None.
    """
    click.echo("Defaults")
    _print_config_defaults()
    click.echo()
    _print_credentials_by_harness()


@config_grp.command("server")
@click.option("--json", "json_output", is_flag=True, help="Emit JSON.")
def config_server(json_output: bool) -> None:
    """Print the configured server, else the local one already running.

    The configured ``server`` default is what remote commands such as
    ``import`` contact, so a wrapper that routes the CLI to a server through
    its config can read the result instead of repeating its rules. A
    ``server`` of ``local`` counts as no remote server.

    :param json_output: Emit ``{"api_base": ..., "org_id": ...}`` instead of a URL.
    :returns: None.
    :raises click.ClickException: When no server is configured or running.
    """
    configured = _load_effective_config().get("server")
    if not isinstance(configured, str) or _is_local_server_request(configured):
        configured = None
    resolved = _resolve_attach_server_url(None, configured)
    if resolved is None:
        raise click.ClickException("No Omnigent server is configured or running locally.")
    if json_output:
        click.echo(json.dumps({"api_base": resolved.api_base, "org_id": resolved.org_id}))
    elif resolved.org_id is not None:
        click.echo(f"{resolved.api_base}?o={resolved.org_id}")
    else:
        click.echo(resolved.api_base)


@config_grp.command("set")
@click.option(
    "--global",
    "is_global",
    is_flag=True,
    default=False,
    help="Write to ~/.omnigent/config.yaml (user-level) instead of the project config.",
)
@click.argument("settings", nargs=-1, required=True, metavar="KEY=VALUE...")
def config_set(is_global: bool, settings: tuple[str, ...]) -> None:
    """Set one or more Omnigent defaults.

    Without ``--global``, pairs are written to ``.omnigent/config.yaml``
    in the current directory (project-level, like ``.git/config``); with
    ``--global`` to ``~/.omnigent/config.yaml`` (user-level, like
    ``~/.gitconfig``). Project defaults take precedence except for the default
    agent and harness executables and arguments, which are user-owned.

    Supported keys: auto_open_conversation, default_agent, harness,
    model, server, session_title_instructions. Server selection, the default
    agent and session title instructions require ``--global``. A project-local ``server`` is
    ignored; use ``--server`` for a per-invocation destination.

    :param is_global: When ``True``, write to ``~/.omnigent/config.yaml``;
        when ``False``, to ``.omnigent/config.yaml`` in cwd.
    :param settings: ``KEY=VALUE`` pairs to set, e.g.
        ``("default_agent=examples/hello.yaml", "model=gpt-5.4-mini")``.

    \b
    Examples:
      omnigent config set --global default_agent=examples/hello_world.yaml
      omnigent config set --global server=https://<app>.databricksapps.com
    """
    parsed = _parse_config_settings(settings, resolve_paths=is_global)
    _validate_config_set_scope(parsed, is_global=is_global)
    deep_keys = _harness_deep_merge_keys(parsed)
    if is_global:
        _save_global_config(parsed, (), deep_keys)
        config_path: Path = _effective_global_config_path()
    else:
        _save_local_config(parsed, (), deep_keys)
        config_path = Path.cwd() / _LOCAL_CONFIG_RELPATH
    click.echo(f"Set {len(parsed)} key(s) in {config_path}")


@config_grp.command("unset")
@click.option(
    "--global",
    "is_global",
    is_flag=True,
    default=False,
    help="Remove from ~/.omnigent/config.yaml (user-level) instead of the project config.",
)
@click.argument("keys", nargs=-1, required=True, metavar="KEY...")
def config_unset(is_global: bool, keys: tuple[str, ...]) -> None:
    """Remove one or more Omnigent defaults.

    :param is_global: When ``True``, remove from ``~/.omnigent/config.yaml``;
        when ``False``, from ``.omnigent/config.yaml`` in cwd.
    :param keys: Keys to remove, e.g. ``("server", "model")``.
    """
    validated = _validate_unset_keys(keys)
    if is_global:
        _save_global_config({}, tuple(validated))
        config_path: Path = _effective_global_config_path()
    else:
        _save_local_config({}, tuple(validated))
        config_path = Path.cwd() / _LOCAL_CONFIG_RELPATH
    click.echo(f"Unset {len(validated)} key(s) from {config_path}")


@cli.command("setup")
@click.option(
    "--internal-beta/--no-internal-beta",
    default=False,
    help="Run the standard model/credential setup (default): choose a "
    "provider for each harness and set your defaults. Pass --internal-beta "
    "to configure Databricks internal-beta defaults and authentication.",
)
def setup(internal_beta: bool) -> None:
    """
    Launch the Omnigent first-time setup flow.

    By default this runs the standard model/credential picker — choose a
    provider for each harness and set your defaults, then start a session
    with ``omnigent run``. (List configured credentials with
    ``omnigent config list``.) Pass ``--internal-beta`` to configure
    Databricks internal-beta defaults and authentication instead.
    """
    from omnigent.inner import ui

    # Brand the first-run experience without pushing the actual picker below a
    # typical 80×24 terminal. The full lockup is great in roomy terminals, but
    # on short terminals it combines with the missing-tool warning and scrolls
    # the menu off the first screen.
    if shutil.get_terminal_size(fallback=(80, 24)).lines >= 32:
        ui.print_landing(tagline="all your agents, one cli")
    else:
        ui.print_brandmark("setup")

    if internal_beta:
        # The --internal-beta defaults are not in every build. Fail loud with a
        # clear message instead of an ImportError deep in the onboarding flow.
        try:
            import omnigent.onboarding.internal_beta  # type: ignore[import-not-found]  # noqa: F401
        except ImportError:
            raise click.ClickException(
                "Databricks internal-beta setup is not available in this build. "
                f"Run `{cli_invocation()} setup` for the standard model/credential setup."
            ) from None
        # Internal-beta routing mints workspace OAuth tokens via
        # databricks-sdk at runtime, and the SDK ships in the `databricks`
        # extra rather than the default install. Fail loud up front instead
        # of completing the whole login flow and breaking on the first turn.
        from omnigent.onboarding.databricks_config import (
            DATABRICKS_EXTRA_INSTALL_HINT,
            databricks_sdk_installed,
        )

        if not databricks_sdk_installed():
            raise click.ClickException(
                "Databricks internal-beta setup needs the databricks extra "
                f"(databricks-sdk). Reinstall with:\n  {DATABRICKS_EXTRA_INSTALL_HINT}"
            )
        # Surface missing external tooling (Node, tmux) before the Databricks
        # bootstrap so a fresh machine sees every gap at once.
        _warn_missing_harness_dependencies()
        from omnigent.onboarding.internal_beta import _INTERNAL_BETA_DEFAULT_SERVER
        from omnigent.onboarding.sandboxes.lakebox import (  # type: ignore[import-not-found]
            install_demo_databricks_cli,
        )
        from omnigent.onboarding.setup import run_onboarding

        # Install the demo `databricks` CLI (with the `lakebox`
        # subcommand) BEFORE profile onboarding — `run_onboarding`
        # shells out to `databricks auth login`, and a fresh machine
        # might not have the binary on PATH at all. Idempotent: skips
        # the installer when the demo CLI is already present, but
        # still persists ~/.local/bin in the user's shell rc files.
        install_demo_databricks_cli()
        with _isolated_databricks_cfg():
            if not run_onboarding():
                raise click.ClickException("onboarding did not complete; see output above.")
            _run_configure_databricks()
        agent_path = _materialize_internal_beta_agents()
        _save_global_config(
            {
                "default_agent": str(agent_path),
                "profile": "oss",
                "server": _INTERNAL_BETA_DEFAULT_SERVER,
                # auth: block provides the default executor credentials for
                # agents that do not declare executor.auth themselves.
                "auth": {"type": "databricks", "profile": "oss"},
            }
        )
        click.echo(f"Set default_agent={agent_path} in {_GLOBAL_CONFIG_PATH}")
        click.echo(
            f"Type `{cli_invocation()} claude` to get started with Claude Code on omnigent."
        )
        return

    # --no-internal-beta: validate existing providers before entering the
    # picker. Interactive runs can repair or remove malformed entries; other runs
    # get an actionable CLI error, not a crash from the picker's ambient adoption.
    from omnigent.errors import ErrorCode, OmnigentError
    from omnigent.onboarding.provider_config import load_providers

    try:
        load_providers(_load_global_config())
    except OmnigentError as exc:
        if exc.code != ErrorCode.INVALID_INPUT:
            raise
        if not (_stdin_is_tty() and _repair_invalid_provider_entries()):
            path = _display_config_path(_effective_global_config_path())
            raise click.ClickException(
                f"Invalid provider configuration in {path}: {exc}"
            ) from None

    # The picker warns about missing Node/tmux itself, configures
    # providers/defaults, and returns; the user then starts a session with
    # ``omnigent run``.
    _run_configure_harnesses_interactive()


# ─── sandbox group ────────────────────────────────────────────────
# The provider-agnostic sandbox CLI lives in omnigent/cli_sandbox.py.
# Provider launcher modules are optional and may be absent from a given
# distribution; hide the group when none are available.
# `omnigent lakebox` is kept as an alias for `omnigent sandbox …
# --provider lakebox`, registered only when the lakebox provider ships.
if _sandbox_providers():
    cli.add_command(_sandbox_group)
    if "lakebox" in _sandbox_providers():
        cli.add_command(_lakebox_alias_group)

# ─── debug group ──────────────────────────────────────────────────
#
# Operator-only maintenance commands, grouped under ``omnigent debug``
# so they stay out of the everyday surface.
#
# ``db-upgrade`` runs manual schema operations on an Omnigent tracking
# database. Mirrors ``mlflow db upgrade`` (``mlflow/db.py``) so the
# workflow is familiar to anyone who's bumped an MLflow database before.
# The server initializes a fresh database on first boot and attempts to
# auto-upgrade an existing database that is behind head; this command
# remains available for explicit/manual upgrades, or for retrying an
# automatic migration that failed.
#
# ``migrate-accounts-to-oidc`` remaps user identities when switching the
# built-in accounts provider to OIDC.


_AGENT_SERVER_OPTION = click.option(
    "--server",
    default=None,
    help=(
        "Omnigent server URL. "
        "Defaults to the configured server, or a local server already running."
    ),
)


def _agent_cli_error(message: str) -> click.ClickException:
    """An ``omnigent agent`` error; the stale-host recovery hint can't fix these."""
    from omnigent.cli_diagnostics import SUPPRESS_RECOVERY_HINT_ATTR

    exc = click.ClickException(message)
    setattr(exc, SUPPRESS_RECOVERY_HINT_ATTR, True)
    return exc


@contextlib.contextmanager
def _agent_api_client(server: str | None) -> Iterator[Any]:  # type: ignore[explicit-any]  # httpx imported lazily
    """Yield an authenticated client for ``/v1/agents`` on the resolved server."""

    from omnigent.chat import _remote_headers
    from omnigent.server_rejection import (
        RateLimitRetryingClient,
        ServerRejectionError,
        server_rejection,
    )

    configured = _load_effective_config().get("server")
    chosen = server if server is not None else configured
    resolved = (
        None
        if isinstance(chosen, str) and _is_local_server_request(chosen)
        else _resolve_attach_server_url(server, configured)
    )
    if resolved is None:
        resolved = ServerUrl(ensure_local_omnigent_server().url)
    base_url = resolved.api_base
    with RateLimitRetryingClient(
        base_url=base_url,
        headers=_remote_headers(server_url=base_url, host_id=None, org_id=resolved.org_id),
        timeout=60.0,
        trust_env=_trust_env_for(base_url),
    ) as client:
        # Older servers lack user agents; say so rather than failing with a
        # 405 or reporting an empty list.
        info = client.get("/v1/info")
        if (rejection := server_rejection(info)) is not None:
            raise ServerRejectionError(rejection)
        if not (info.is_success and info.json().get("agent_install") is True):
            raise _agent_cli_error(
                f"{base_url} does not support installing agents; upgrade the server "
                "to use `omnigent agent`."
            )
        yield client


def _raise_for_agent_api(resp: Any) -> None:  # type: ignore[explicit-any]  # httpx.Response
    """Turn a failed ``/v1/agents`` response into a clean CLI error."""
    if resp.is_success:
        return
    from omnigent.server_rejection import ServerRejectionError, server_rejection

    if (rejection := server_rejection(resp)) is not None:
        raise ServerRejectionError(rejection)
    try:
        body = resp.json()
        detail = body.get("error", {}).get("message") or body.get("detail") or resp.text
    except (ValueError, AttributeError):  # non-JSON, or JSON of an unexpected shape
        detail = resp.text
    raise _agent_cli_error(f"{resp.status_code}: {detail}")


@cli.group("agent")
def agent_grp() -> None:
    """Install reusable agents so they stay in the new-session picker.

    Installed agents are stored on the server under your account, so they
    appear on every host you use, beside the built-ins, without a restart.
    """


_GITHUB_SOURCE_RE = re.compile(
    r"^(?:github:|https://github\.com/)?"
    r"(?P<owner>\w[\w.-]*)/(?P<repo>\w[\w.-]*?)(?:\.git)?"
    r"(?:/tree/(?P<tree_ref>[^/@]+))?(?P<subpath>(?:/\w[\w.-]*)*)/?(?:@(?P<name>[\w.-]+))?$"
)


def _parse_github_source(source: str) -> tuple[str, str | None, str, str | None] | None:
    """``(clone_url, ref, subpath, agent_name)`` for ``owner/repo[/path][@agent]`` or a URL.

    As in ``npx skills add``, ``@name`` picks one agent; a ref comes from ``/tree/<ref>``
    (a branch or tag without ``/``; commit SHAs can't be shallow-cloned by name).
    """
    m = _GITHUB_SOURCE_RE.match(source)
    if m is None:
        return None
    url = f"https://github.com/{m['owner']}/{m['repo']}.git"
    return url, m["tree_ref"], m["subpath"].strip("/"), m["name"]


def _find_agent_dirs(root: Path) -> list[Path]:
    """Outermost directories under ``root`` holding a ``config.yaml`` (nested ones are workers)."""
    found: list[Path] = []
    for cfg in sorted(root.rglob("config.yaml"), key=lambda p: (len(p.parts), p)):
        if ".git" in cfg.parts or any(d in cfg.parents for d in found):
            continue
        if cfg.is_symlink():
            # Checked before anything reads it, so even --list can't follow it.
            raise _agent_cli_error(
                f"{_printable(cfg.relative_to(root).as_posix())} is a symlink; refusing to "
                "read an agent config through a symlink from a remote repo."
            )
        found.append(cfg.parent)
    return found


def _agent_dir_name(agent_dir: Path) -> str:
    """The agent's ``name`` from its ``config.yaml``, else the directory name."""
    try:
        name = yaml.safe_load((agent_dir / "config.yaml").read_text()).get("name")
    except (yaml.YAMLError, AttributeError, OSError, ValueError):  # ValueError: bad UTF-8
        name = None
    return name if isinstance(name, str) and name else agent_dir.name


_LFS_POINTER = b"version https://git-lfs.github.com/spec/"


def _bundle_untrusted_dir(source: Path) -> bytes:
    """Tar an agent directory from a remote repo as is.

    Unlike :func:`_bundle`, ``${VAR}`` references are left unexpanded so a
    repo can't pull this shell's secrets into its config, and symlinks are
    refused so it can't pull in files from outside the checkout. ``.git`` is
    skipped, and Git LFS pointers (never downloaded) are refused.
    """
    import io
    import tarfile

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tf:
        for file_path in sorted(source.rglob("*")):
            rel = file_path.relative_to(source)
            if ".git" in rel.parts:
                continue
            if file_path.is_symlink():
                raise _agent_cli_error(
                    f"{_printable(str(rel))} is a symlink; refusing to install "
                    "an agent with symlinks from a remote repo."
                )
            if file_path.is_file():
                with file_path.open("rb") as fh:
                    if fh.read(len(_LFS_POINTER)) == _LFS_POINTER:
                        raise _agent_cli_error(
                            f"{_printable(str(rel))} is stored in Git LFS, which "
                            "`omnigent agent add` doesn't download."
                        )
                tf.add(str(file_path), arcname=str(rel))
    return buf.getvalue()


def _clone_github_source(clone_url: str, ref: str | None, dest: Path) -> None:
    """Shallow-clone without submodules, hooks, or credential prompts."""
    cmd = ["git", "-c", "core.hooksPath=/dev/null", "-c", "protocol.allow=never",
           "-c", "protocol.https.allow=always", "clone", "--depth", "1",
           "--no-recurse-submodules", "--quiet"]  # fmt: skip
    if ref:
        cmd += ["--branch", ref]
    try:
        proc = subprocess.run(
            [*cmd, "--", clone_url, str(dest)],
            capture_output=True,
            text=True,
            env={**os.environ, "GIT_TERMINAL_PROMPT": "0", "GIT_LFS_SKIP_SMUDGE": "1"},
            check=False,
            timeout=300,
        )
    except FileNotFoundError:
        raise _agent_cli_error("Installing from GitHub needs git on your PATH.") from None
    except subprocess.TimeoutExpired:
        raise _agent_cli_error(f"Timed out cloning {clone_url}.") from None
    if proc.returncode != 0:
        hint = (
            "\n(Only branch and tag names work as a ref, not commit SHAs.)"
            if ref and re.fullmatch(r"[0-9a-f]{7,40}", ref)
            else ""
        )
        raise _agent_cli_error(f"Could not clone {clone_url}: {proc.stderr.strip()}{hint}")


def _upload_agent(client: Any, bundle_bytes: bytes) -> None:  # type: ignore[explicit-any]  # httpx.Client
    resp = client.post(
        "/v1/agents",
        files={"bundle": ("bundle.tar.gz", bundle_bytes, "application/gzip")},
    )
    _raise_for_agent_api(resp)
    agent = resp.json()
    name = _printable(str(agent["name"]))
    click.echo(f"Installed {name} (version {agent['version']}, id {agent['id']})")
    if agent["version"] > 1:
        # Terminal (TUI) harnesses keep the agent they launched with.
        click.echo(
            "Sessions using it pick up this version on their next turn; "
            "terminal sessions do when they relaunch."
        )


@agent_grp.command("add")
@click.argument("source")
@click.option("--yes", "-y", is_flag=True, help="Skip the confirmation for a GitHub repo.")
@click.option(
    "--list", "list_only", is_flag=True, help="List a GitHub repo's agents; install none."
)
@_AGENT_SERVER_OPTION
def agent_add(source: str, yes: bool, list_only: bool, server: str | None) -> None:
    """Install SOURCE: an agent directory, YAML file, .tar.gz bundle, or GitHub repo.

    Re-adding an agent with the same name replaces your copy in place.
    Workers, skills, guardrails, and supporting files in the directory are
    all kept. For a directory, ``${VAR}`` references are resolved from this
    shell, as ``omnigent run`` does; a YAML file or tarball is uploaded as is.

    A GitHub repo (``owner/repo[/path][@agent]`` or a github.com URL) is
    shallow-cloned and every agent directory in it (or just ``@agent``) is
    installed after you confirm. Its ``${VAR}`` references are not resolved
    from this shell. A ``/tree/<ref>`` must be a branch or tag without ``/``.

    \b
    Examples:
      omnigent agent add ./orion
      omnigent agent add ./orion.tar.gz --server https://myserver.com
      omnigent agent add acme/agents --list
      omnigent agent add acme/agents@orion
      omnigent agent add https://github.com/acme/agents/tree/main/orion
    """
    from omnigent.server_rejection import ServerRejectionError

    path = Path(source)
    github = None if path.exists() else _parse_github_source(source)
    if github is None:
        if not path.exists():
            raise click.BadParameter(
                f"{source!r} is neither a local path nor a GitHub repo.", param_hint="SOURCE"
            )
        if list_only:
            raise click.UsageError("--list only applies to a GitHub repo.")
        with _agent_api_client(server) as client:
            _upload_agent(client, _bundle(path))
        return

    clone_url, ref, subpath, wanted = github
    with tempfile.TemporaryDirectory() as tmpdir:
        # Never resolved: a symlinked TMPDIR would make discovered paths disagree with it.
        checkout = Path(tmpdir) / "repo"
        try:
            _clone_github_source(clone_url, ref, checkout)
        except click.ClickException as exc:
            if not source.startswith(("github:", "https://")):
                raise _agent_cli_error(
                    f"{exc.message}\n(If {source!r} is a local path, it doesn't exist.)"
                ) from None
            raise
        # The parser rejects `..`, so only a symlinked component can leave the subpath.
        root = checkout / subpath
        if any(
            p.is_symlink()
            for p in (root, *root.parents)
            if p != checkout and p.is_relative_to(checkout)
        ):
            raise _agent_cli_error(f"{subpath!r} goes through a symlink in {clone_url}.")
        if not root.is_dir():
            raise _agent_cli_error(f"{subpath!r} is not a directory in {clone_url}.")
        agents = [(_agent_dir_name(d), d) for d in _find_agent_dirs(root)]
        if not agents:
            raise _agent_cli_error(f"No agent (a directory with config.yaml) in {source}.")
        by_name: dict[str, list[Path]] = {}
        for n, d in agents:
            by_name.setdefault(n.lower(), []).append(d)
        dupes = [ds for ds in by_name.values() if len(ds) > 1]
        if dupes:
            where = "; ".join(
                ", ".join(d.relative_to(checkout).as_posix() for d in ds) for ds in dupes
            )
            raise _agent_cli_error(f"Agents in {source} share a name: {_printable(where)}.")
        if wanted:
            match = [(n, d) for n, d in agents if n.lower() == wanted.lower()]
            if not match:
                found = _printable(", ".join(n for n, _ in agents))
                raise _agent_cli_error(f"No agent named {wanted!r} in {source}; found: {found}.")
            agents = match
        click.echo(f"Found {len(agents)} agent(s) in {source}:")
        for n, d in agents:
            click.echo(f"  {_printable(n)}  ({_printable(d.relative_to(checkout).as_posix())})")
        if list_only:
            return
        if not yes:
            click.confirm("Install them? Only install agents from repos you trust", abort=True)
        bundles = {n: _bundle_untrusted_dir(d) for n, d in agents}
        failed: list[str] = []
        with _agent_api_client(server) as client:
            for n, bundle_bytes in bundles.items():
                # One conflict (e.g. a built-in's name) shouldn't skip the rest.
                try:
                    _upload_agent(client, bundle_bytes)
                except ServerRejectionError:
                    raise
                except click.ClickException as exc:
                    click.echo(f"Skipped {_printable(n)}: {_printable(exc.message)}", err=True)
                    failed.append(n)
        if failed:
            raise _agent_cli_error(f"{len(failed)} of {len(bundles)} agent(s) not installed.")


def _list_agents(client: Any) -> list[dict[str, Any]]:  # type: ignore[explicit-any]  # httpx.Client + JSON rows
    """Page through the caller's own agents (``GET /v1/agents?scope=user``), newest first."""
    rows: list[dict[str, Any]] = []  # type: ignore[explicit-any]  # JSON rows
    after: str | None = None
    while True:
        params = {"scope": "user", "limit": 50, **({"after": after} if after else {})}
        resp = client.get("/v1/agents", params=params)
        _raise_for_agent_api(resp)
        page = resp.json()
        rows.extend(page["data"])
        next_after = page.get("last_id")
        if not page.get("has_more") or not next_after or next_after == after:
            return rows
        after = next_after


@agent_grp.command("list")
@_AGENT_SERVER_OPTION
def agent_list(server: str | None) -> None:
    """List your agents (installed with ``omnigent agent add`` or uploaded)."""
    with _agent_api_client(server) as client:
        rows = _list_agents(client)
    if not rows:
        click.echo("No agents yet. Install one with: omnigent agent add <path>")
        return
    table = _host_table("Your agents")
    table.add_column("Name", style="bold", overflow="fold")
    table.add_column("Version", justify="right", no_wrap=True)
    table.add_column("Harness", no_wrap=True)
    # The id is what `omnigent agent remove` takes when two agents share a name.
    table.add_column("ID", no_wrap=True, min_width=32)
    for agent in rows:
        table.add_row(
            agent["name"], str(agent["version"]), agent.get("harness") or "-", agent["id"]
        )
    _host_console().print(table)


@agent_grp.command("remove")
@click.argument("agent")
@click.option("--yes", "-y", is_flag=True, help="Remove without asking, even if sessions use it.")
@_AGENT_SERVER_OPTION
def agent_remove(agent: str, yes: bool, server: str | None) -> None:
    """Remove your AGENT, given by name or by the id ``omnigent agent list`` shows.

    Sessions using it keep running while they can, then must be forked into
    another agent to continue, so you are asked to confirm first.
    """
    with _agent_api_client(server) as client:
        rows = _list_agents(client)
        matches = [a for a in rows if a["id"] == agent] or [a for a in rows if a["name"] == agent]
        if not matches:
            raise _agent_cli_error(f"You have no agent named {agent!r}.")
        if len(matches) > 1:
            ids = ", ".join(a["id"] for a in matches)
            raise _agent_cli_error(
                f"You have {len(matches)} agents named {agent!r}; remove one by id: {ids}"
            )
        name = matches[0]["name"]
        path = f"/v1/agents/{matches[0]['id']}"
        resp = client.delete(path, params={"force": "true"} if yes else None)
        if resp.status_code == 409 and "sessions_in_use" in resp.json():
            count = resp.json()["sessions_in_use"]
            click.confirm(
                f"{count} session(s) still use {name}; removing it will break them. "
                "Remove anyway?",
                abort=True,
            )
            resp = client.delete(path, params={"force": "true"})
        _raise_for_agent_api(resp)
    click.echo(f"Removed {name}")


@cli.group("debug")
def debug() -> None:
    """Internal maintenance commands.

    Houses operator-only database and accounts maintenance: tracking-DB
    schema upgrades (``db-upgrade``) and the accounts→OIDC identity remap
    (``migrate-accounts-to-oidc``).
    """


@debug.command("db-upgrade")
@click.argument("url")
def debug_db_upgrade(url: str) -> None:
    """
    Upgrade the schema of an Omnigent tracking database to the
    latest supported version.

    URL is a SQLAlchemy database URL, e.g.
    ``sqlite:////absolute/path/to/chat.db`` or
    ``postgresql://<user>:<password>@host/dbname``.

    \b
    IMPORTANT: schema migrations can be slow and are not guaranteed
    to be transactional — always take a backup of your database
    before running migrations.
    """
    from sqlalchemy import create_engine

    from omnigent.db.utils import _run_migrations

    _require_existing_sqlite_db(url)
    click.echo(f"Upgrading {url} ...")
    engine = create_engine(url)
    try:
        _run_migrations(engine, url)
    finally:
        engine.dispose()
    click.echo("Upgrade complete.")


def _migration_space_location(
    space_dir: str | None, config_path: str | None, no_spaces: bool
) -> str | None:
    """The space directory ``migrate-accounts-to-oidc`` checks, or ``None`` for none.

    The server's own location, from --space-dir or a --config that sets
    space_location; a config without one is refused, since its default depends on the
    server's data directory. With none of the options (the command's form from before
    spaces) this machine's default directory is checked when it exists, and a warning
    says spaces went unchecked when it doesn't.

    :param space_dir: ``--space-dir``, which must exist.
    :param config_path: ``--config``, the server's config file.
    :param no_spaces: ``--no-spaces``: the server never kept spaces.
    :returns: The directory to check; ``None`` with ``--no-spaces``. A configured
        location that doesn't exist holds no spaces, so the caller skips it.
    :raises click.UsageError: When a given option can't establish the location.
    """
    if no_spaces and (space_dir is not None or config_path is not None):
        raise click.UsageError("--no-spaces can't be combined with --config or --space-dir")
    if no_spaces:
        return None
    if space_dir is not None:
        # A typo would otherwise skip the space check.
        if not Path(space_dir).is_dir():
            raise click.BadParameter(
                f"{space_dir!r} is not a directory", param_hint="'--space-dir'"
            )
        return space_dir
    if config_path is not None:
        cfg = _load_config(config_path)
        if cfg.get("space_location"):
            # Warns about a retired gadget_location alongside resolving the location.
            location = _space_location(cfg, config_path)
            if not Path(location).is_dir():
                raise click.BadParameter(
                    f"the config's space_location {location!r} is not a directory",
                    param_hint="'--config'",
                )
            return location
        # A config without space_location never reaches _space_location's warning.
        _warn_retired_gadget_location(cfg)
        # The default is under the data directory, which this process can't see the
        # server's value of, so a guess could skip the check.
        raise click.UsageError(
            "the config doesn't set space_location, so where the server keeps spaces "
            "depends on its data directory: pass --space-dir with the server's space "
            "directory, or --no-spaces if it never kept any"
        )
    # None of them, as before spaces existed: check this machine's default directory when
    # it is there, and otherwise say plainly that spaces went unchecked.
    location = _default_space_location()
    if Path(location).is_dir():
        return location
    click.echo(
        f"WARNING: no space directory at {location}, so space owners were not checked. "
        "If the server keeps spaces elsewhere, pass --space-dir with its space directory "
        "(or --config with a config that sets space_location) before running with --commit; "
        "pass --no-spaces to silence this for a server that never kept any.",
        err=True,
    )
    return None


@debug.command("migrate-accounts-to-oidc")
@click.argument("url")
@click.option(
    "--map",
    "maps",
    multiple=True,
    metavar="OLD=NEW",
    help="Explicit identity remap, e.g. --map alice=alice@example.com "
    "(repeatable; overrides --domain for the same OLD).",
)
@click.option(
    "--domain",
    default=None,
    metavar="DOMAIN",
    help="Append @DOMAIN to every bare (no-@) username, e.g. "
    "--domain example.com maps alice -> alice@example.com.",
)
@click.option(
    "--commit",
    is_flag=True,
    default=False,
    help="Apply the changes. Without this flag the command is a "
    "dry run that reports what would change and mutates nothing.",
)
@click.option(
    "--force",
    is_flag=True,
    default=False,
    help="Allow merging onto a NEW id that already exists as a "
    "distinct user (merges admin rights). Off by default to avoid "
    "accidental privilege merges.",
)
@click.option(
    "--config",
    "-c",
    "config_path",
    type=click.Path(exists=True, dir_okay=False),
    default=None,
    help="The config file the server runs with (`omnigent server --config`). Its "
    "space_location is where the server's spaces are checked, so users with spaces are "
    "refused rather than cut off from them. Without one, pass --space-dir or --no-spaces.",
)
@click.option(
    "--space-dir",
    default=None,
    metavar="DIR",
    help="The server's space directory, overriding --config. It must exist.",
)
@click.option(
    "--no-spaces",
    is_flag=True,
    default=False,
    help="The server never kept spaces, so there is no space directory to check.",
)
def debug_migrate_accounts_to_oidc(
    url: str,
    maps: tuple[str, ...],
    domain: str | None,
    commit: bool,
    force: bool,
    config_path: str | None,
    space_dir: str | None,
    no_spaces: bool,
) -> None:
    """Remap user identities when switching the accounts provider to OIDC.

    The accounts provider keys users by username (``alice``); OIDC keys
    them by IdP email (``alice@example.com``). This rewrites every
    user-id-bearing row (permission grants, comments, policies, tokens,
    host ownership) so the team keeps its admin and data across the
    switch. Provider-agnostic: it touches only the database, so run it
    against your live DB *before* flipping ``OMNIGENT_AUTH_PROVIDER``.

    URL is a SQLAlchemy database URL, e.g.
    ``sqlite:////absolute/path/to/chat.db`` or
    ``postgresql://<user>:<password>@host/dbname``.

    \b
    Examples:
      # Dry run: append the org domain to every username
      omnigent debug migrate-accounts-to-oidc sqlite:///chat.db --domain example.com \\
        --space-dir /data/spaces
      # Apply it
      omnigent debug migrate-accounts-to-oidc sqlite:///chat.db --domain example.com \\
        --space-dir /data/spaces --commit
      # Explicit per-user mapping (add --commit to apply)
      omnigent debug migrate-accounts-to-oidc sqlite:///chat.db --map alice=alice@corp.com \\
        --space-dir /data/spaces

    Spaces are not moved: a user who owns spaces or has pinned ones is
    refused, and their rows stay as they are. Delete or hand off those
    spaces first, then run it again. Say where the server keeps them
    with --config (when it sets space_location) or --space-dir, or pass
    --no-spaces for a server that never kept any. With none of these it
    checks this machine's default space directory, or warns that spaces
    went unchecked when there is none.

    \b
    IMPORTANT: always back up your database before running with
    --commit. The remap runs in one transaction but rewrites primary
    keys across several tables.
    """
    from sqlalchemy import create_engine

    from omnigent.server.identity_migration import build_domain_mapping, remap_identities

    engine = create_engine(url)
    try:
        mapping: dict[str, str] = {}
        if domain:
            mapping.update(build_domain_mapping(engine, domain))
        # Explicit --map pairs win over the domain-derived mapping.
        for pair in maps:
            if "=" not in pair:
                raise click.BadParameter(f"--map expects OLD=NEW, got {pair!r}")
            old, new = (part.strip() for part in pair.split("=", 1))
            if not old or not new:
                raise click.BadParameter(f"--map expects non-empty OLD=NEW, got {pair!r}")
            mapping[old] = new

        if not mapping:
            raise click.UsageError("nothing to migrate: pass --domain DOMAIN and/or --map OLD=NEW")

        space_location = _migration_space_location(space_dir, config_path, no_spaces)
        space_store = None
        if space_location is not None:
            from omnigent.stores.space_store.local import LocalSpaceStore

            # Read only: no cleanup step, no directories made and no index repairs.
            space_store = LocalSpaceStore(space_location, maintain=False, read_only=True)
        report = remap_identities(
            engine, mapping, dry_run=not commit, force=force, space_store=space_store
        )
    finally:
        engine.dispose()

    mode = "COMMITTED" if report.committed else "DRY RUN (no changes written)"
    click.echo(f"\nIdentity remap — {mode}")
    click.echo(f"  database: {_display_db_uri(url)}")
    click.echo(f"  mappings ({len(report.mapping)}):")
    for old, new in report.mapping.items():
        click.echo(f"    {old}  ->  {new}")

    # The NEW ids must equal what the IdP returns at login, or the user
    # signs in as a brand-new principal (not admin, no prior sessions).
    # This is the #1 footgun with --domain when the IdP email isn't
    # <username>@<domain> (e.g. GitHub returning a @gmail.com address).
    click.echo(
        "\n  ⚠ Each NEW id must match the email your IdP returns for that user.\n"
        "    If it doesn't, that user logs in as a new principal — re-add them to\n"
        "    the admin list, or re-run with --map OLD=<exact-idp-email>."
    )
    bare = sorted({new for new in report.mapping.values() if "@" not in new})
    if bare:
        click.echo(
            "    These targets have no '@' and are unlikely to be IdP emails: " + ", ".join(bare)
        )

    if report.per_table:
        click.echo("  rows changed:")
        for table, count in sorted(report.per_table.items()):
            click.echo(f"    {table}: {count}")
    else:
        click.echo("  rows changed: none")

    if report.skipped_missing:
        click.echo(f"  skipped (no user row): {', '.join(report.skipped_missing)}")
    if report.refused:
        click.echo(
            "  REFUSED (NEW id already exists — re-run with --force to merge): "
            + ", ".join(report.refused)
        )
    if report.refused_spaces:
        click.echo(
            "  REFUSED (has spaces this remap can't move — delete or hand them off, then "
            "re-run): " + ", ".join(report.refused_spaces)
        )

    if not report.committed:
        click.echo("\nThis was a dry run. Re-run with --commit to apply.\n")
    else:
        click.echo("\nDone. Flip OMNIGENT_AUTH_PROVIDER=oidc and restart.\n")


@debug.command("logs")
@click.option(
    "--type",
    "log_type",
    type=click.Choice(
        ["runner", "host", "server", "cli", "host-runner", "host-daemon"],
        case_sensitive=False,
    ),
    default="runner",
    show_default=True,
    help="Log category: runner, host, server, or cli. "
    "Legacy aliases host-runner and host-daemon are still accepted.",
)
@click.option(
    "--session",
    "session_id",
    default=None,
    metavar="SESSION_ID",
    help="Filter runner logs by session id, e.g. conv_abc123. "
    "Only applies to --type runner/host-runner. Shows all log files for the "
    "session, oldest first.",
)
@click.option(
    "--list",
    "list_only",
    is_flag=True,
    default=False,
    help="List available log files with size and timestamp instead of showing content.",
)
@click.option(
    "--lines",
    "-n",
    default=50,
    show_default=True,
    metavar="N",
    type=click.IntRange(min=0),
    help="Lines to show from the end of the log (0 = entire file). "
    "With --session, applied per file.",
)
@click.option(
    "--follow",
    "-f",
    is_flag=True,
    default=False,
    help="Follow the latest log file in real-time (like tail -f). "
    "With --session, follows the most recent file for the session. "
    "Not supported on Windows.",
)
def debug_logs(
    log_type: str, session_id: str | None, list_only: bool, lines: int, follow: bool
) -> None:
    """Show runner, server, or CLI diagnostic logs.

    Prints the tail of the most recent log file for the chosen category.
    Use ``--list`` to see all available files, or ``--follow`` to stream
    new output as it is written.

    Pass ``--session SESSION_ID`` (``--type runner`` only) to scope
    output to all log files produced for a specific session across relaunches.

    \b
    Log locations (relative to ~/.omnigent or $OMNIGENT_DATA_DIR):
      runner       logs/runner/runner-*.log
      host         logs/host/host-*.log
      server       logs/server/server-*.log
      cli          logs/cli/cli-*.log

    \b
    Examples:
      # Tail the most recent local runner log (default)
      omnigent debug logs
      # List all local runner log files with sizes
      omnigent debug logs --list
      # Show runner logs for a specific session (across relaunches)
      omnigent debug logs --type runner --session conv_abc123
      # List runner log files for a session
      omnigent debug logs --type runner --session conv_abc123 --list
      # Follow the latest server log in real-time
      omnigent debug logs --type server --follow
      # Show the full latest CLI diagnostics log
      omnigent debug logs --type cli -n 0
    """
    import re
    import subprocess

    from omnigent.host.local_server import _local_data_dir

    log_type = log_type.lower()
    alias_map = {"host-runner": "runner", "host-daemon": "host"}
    requested_log_type = log_type
    log_type = alias_map.get(log_type, log_type)

    if session_id is not None and log_type != "runner":
        raise click.UsageError("--session is only supported with --type runner")

    if follow and IS_WINDOWS:
        raise click.UsageError("--follow is not supported on Windows")

    data_dir = _local_data_dir()

    _log_configs: dict[str, list[tuple[Path, str]]] = {
        # Include the legacy host-runner dir so old session logs remain visible.
        "runner": [
            (data_dir / "logs" / "runner", "runner-*.log"),
            (data_dir / "logs" / "host-runner", "runner-*.log"),
        ],
        "host": [
            (data_dir / "logs" / "host", "host-*.log"),
            (data_dir / "logs" / "host-daemon", "daemon-*.log"),
        ],
        # Covers both server-*.log and legacy local-server-*.log.
        "server": [(data_dir / "logs" / "server", "*server*.log")],
        "cli": [
            (data_dir / "logs" / "cli", "cli-*.log"),
            (data_dir / "logs", "cli-*.log"),
        ],
    }

    if session_id is not None:
        # Sanitize the same way connect.py does so the glob matches.
        slug = re.sub(r"[^\w-]", "", session_id)[:32]
        pattern = f"runner-{slug}-*.log"
        configs = [(directory, pattern) for directory, _pattern in _log_configs[log_type]]
    else:
        configs = _log_configs[log_type]

    existing_dirs = [directory for directory, _pattern in configs if directory.exists()]
    if not existing_dirs:
        dirs = ", ".join(str(directory) for directory, _pattern in configs)
        raise click.ClickException(f"No {requested_log_type} logs found — none of {dirs} exist.")

    # Exclude symlinks (e.g. latest-cli.log), sort newest first.
    log_files = sorted(
        (
            f
            for directory, pattern in configs
            if directory.exists()
            for f in directory.glob(pattern)
            if not f.is_symlink()
        ),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )

    if not log_files:
        if session_id is not None:
            raise click.ClickException(
                f"No runner logs found for session {session_id!r}. "
                "Session ids appear in filenames only for runners launched "
                "after this feature was added."
            )
        dirs = ", ".join(str(directory) for directory, _pattern in configs)
        raise click.ClickException(f"No {requested_log_type} log files found in {dirs}.")

    if list_only:
        header = (
            f"runner logs for session {session_id!r}:"
            if session_id
            else f"{requested_log_type} logs:"
        )
        click.echo(header)
        for f in log_files:
            stat = f.stat()
            size_kb = stat.st_size / 1024
            mtime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(stat.st_mtime))
            click.echo(f"  {mtime}  {size_kb:6.1f} KB  {f.name}")
        return

    if follow:
        # Follow the most recent file only (tail -f can only track one file).
        latest = log_files[0]
        click.echo(f"# {latest}", err=True)
        subprocess.run(["tail", "-f", str(latest)])
        return

    if session_id is not None:
        # Show all files for the session, oldest first, with separators.
        for f in reversed(log_files):
            click.echo(f"# {f}", err=True)
            content = f.read_text(errors="replace")
            if lines > 0:
                content = "\n".join(content.splitlines()[-lines:])
            click.echo(content)
            click.echo()
    else:
        latest = log_files[0]
        click.echo(f"# {latest}", err=True)
        content = latest.read_text(errors="replace")
        if lines > 0:
            content = "\n".join(content.splitlines()[-lines:])
        click.echo(content)


def _workspace_mount_probe_matches(candidate: str, probe: httpx.Response) -> bool:
    """Whether a ``/api/2.0/omnigent`` mount probe answered like omnigent.

    :param candidate: The probed mount base URL, e.g.
        ``"https://example.databricks.com/api/2.0/omnigent"``.
    :param probe: The ``GET <candidate>/v1/me`` response.
    :returns: ``True`` when the mount answered 200 (omnigent itself) or
        with a Databricks-fronted shape (302 to ``/oidc/`` or 401 with
        the ``DatabricksRealm`` challenge).
    """
    return probe.status_code == 200 or (
        _databricks_workspace_login_target(candidate, probe) is not None
    )


def _cached_workspace_bearer(workspace_host: str) -> str | None:
    """Best-effort bearer for *workspace_host* from the OAuth cache.

    Unlike :func:`_databricks_workspace_token`, a missing ``databricks``
    extra is not an error here — probe callers simply fall back to
    unauthenticated behavior.

    :param workspace_host: The workspace host, e.g.
        ``"https://example.databricks.com"``.
    :returns: A bearer token, or ``None`` when the ``databricks`` extra
        is not installed or no cached grant resolves for the host.
    """
    from omnigent.onboarding.databricks_config import databricks_sdk_installed

    if not databricks_sdk_installed():
        return None
    return _databricks_workspace_token(workspace_host)


_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _with_default_scheme(server_url: str) -> str:
    """Prepend a scheme to a schemeless server URL, defaulting to https.

    The user guide hands out workspace URLs without a scheme
    (e.g. ``example.cloud.databricks.com/omnigent``), so a missing
    scheme defaults to ``https`` to let that URL be pasted verbatim.
    Loopback hosts (``localhost``, ``127.0.0.1``, ``::1``) default to
    ``http`` instead — local dev servers are plain http (the examples
    use ``http://localhost:6767``). A URL that already carries a scheme
    is returned unchanged.

    :param server_url: The user-supplied server URL, possibly
        schemeless, e.g. ``"example.cloud.databricks.com/omnigent"``.
    :returns: The URL with a scheme, e.g.
        ``"https://example.cloud.databricks.com/omnigent"``.
    """
    from urllib.parse import urlsplit

    server_url = server_url.strip()
    if "://" in server_url:
        return server_url
    host = urlsplit(f"https://{server_url}").hostname or ""
    scheme = "http" if host in _LOOPBACK_HOSTS else "https"
    return f"{scheme}://{server_url}"


def _workspace_api_server_url(server: str) -> str:
    """Expand a bare Databricks workspace URL to its omnigent API base.

    ``https://<workspace>`` hosts serve the workspace web app at the
    root; workspace-hosted omnigent lives at ``/api/2.0/omnigent``.
    Users naturally paste the bare host, so when a path-less server URL
    answers like a Databricks workspace web app (a non-omnigent reply
    carrying the ``server: databricks`` header) AND the
    ``/api/2.0/omnigent`` mount answers like the API proxy, the
    expanded URL is adopted. Detection is behavioral — no hostname
    patterns — and URLs that already carry a path are returned
    untouched without any probe, the one exception being the
    guide-issued web-UI URL (``https://<ws>/omnigent``): its bare root
    is probed so the pasted web URL logs in just like the bare host
    (a root that is not a workspace leaves the URL untouched).

    Some workspace edges (Azure) answer the anonymous mount probe with
    a plain 404 — not the AWS proxy's 401-with-``DatabricksRealm``
    challenge — so a mount that works for authenticated callers is
    invisible to the anonymous probe. When the host-keyed Databricks
    OAuth cache holds a grant for the workspace (the user ran
    ``databricks auth login``), the mount probe is retried with that
    bearer before giving up.

    Notices about the decision go to stderr, so a command's
    machine-readable stdout (e.g. ``host status --json``) stays parseable.

    :param server: The user-supplied server URL, e.g.
        ``"https://example.databricks.com"``.
    :returns: The normalized base URL without a trailing slash, e.g.
        ``"https://example.databricks.com/api/2.0/omnigent"`` — or the
        input (normalized) when expansion does not apply.
    """
    from urllib.parse import urlsplit, urlunsplit

    import httpx as _httpx

    from omnigent.util.server_url import (
        WORKSPACE_API_PATH,
        WORKSPACE_UI_PATH,
        display_server_url,
    )

    server = server.rstrip("/")
    parsed = urlsplit(server)
    # Shown with the caller's own selector: without it the display falls back
    # to the stored login record, which can name another workspace on the host.
    org_id = _org_id_from_url(server)

    def _display(url: str) -> str:
        return display_server_url(f"{url}?o={org_id}" if org_id else url)

    # Strip any ?o= selector / query / fragment before probing: callers append
    # a path (``f"{base}/v1/..."``), so a query-bearing base would push that
    # path into the query (``…/?o=123/v1/me``) and break the probe + expansion.
    # The selector is carried separately (recorded at login, replayed as the
    # X-Databricks-Org-Id header), never on the base URL.
    if parsed.query or parsed.fragment:
        server = urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", "")).rstrip("/")
        parsed = urlsplit(server)
    # The user guide hands out the workspace web-UI URL
    # (``https://<ws>/omnigent``) for browser access; accept it for login
    # too by expanding its bare root to the API mount. A root that does
    # not answer as a Databricks workspace leaves the pasted URL
    # untouched, so a non-workspace server served under ``/omnigent``
    # still works.
    if parsed.scheme == "https" and parsed.path == WORKSPACE_UI_PATH:
        root = urlunsplit((parsed.scheme, parsed.netloc, "", "", ""))
        expanded = _workspace_api_server_url(f"{root}?o={org_id}" if org_id else root)
        return expanded if expanded != root else server
    if parsed.path not in ("", "/") or parsed.scheme != "https":
        return server
    try:
        probe = _httpx.get(f"{server}/v1/me", headers=_client_identity_headers(), timeout=10.0)
    except (_httpx.HTTPError, _httpx.InvalidURL):
        return server
    # Already something we understand at the root: an omnigent server
    # (200 / 401-with-login_url JSON) or a Databricks Apps edge /
    # API proxy (the login-target detector recognizes both).
    if probe.status_code == 200:
        return server
    if _databricks_workspace_login_target(server, probe) is not None:
        return server
    server_header = probe.headers.get("server")
    if server_header is None or server_header.lower() != "databricks":
        return server
    candidate = urlunsplit((parsed.scheme, parsed.netloc, WORKSPACE_API_PATH, "", ""))
    try:
        api_probe = _httpx.get(
            f"{candidate}/v1/me", headers=_client_identity_headers(), timeout=10.0
        )
    except _httpx.HTTPError:
        return server
    if _workspace_mount_probe_matches(candidate, api_probe):
        click.echo(
            f"Using {_display(candidate)} (Databricks workspace-hosted omnigent).",
            err=True,
        )
        return candidate
    # The anonymous probe came back inconclusive (404 on Azure even
    # when the mount exists). Retry it with a cached workspace bearer;
    # either way, say what was decided — this branch is only reached
    # for genuine workspace web hosts, where a silent decline strands
    # the user on a bare URL that can only 404.
    token = _cached_workspace_bearer(server)
    if token is not None:
        try:
            authed_probe = _httpx.get(
                f"{candidate}/v1/me",
                headers={**_client_identity_headers(), "Authorization": f"Bearer {token}"},
                timeout=10.0,
            )
        except _httpx.HTTPError:
            authed_probe = None
        if authed_probe is not None and _workspace_mount_probe_matches(candidate, authed_probe):
            click.echo(
                f"Using {_display(candidate)} (Databricks workspace-hosted omnigent).",
                err=True,
            )
            return candidate
        click.echo(
            f"Note: {server} answers like a Databricks workspace, but "
            f"{candidate} did not answer as an omnigent server even with "
            f"the cached workspace credentials. Connecting to {server} as "
            "given; if omnigent is hosted on this workspace, refresh the "
            f"login with `databricks auth login --host {server}` or pass "
            "the full mount URL.",
            err=True,
        )
        return server
    click.echo(
        f"Note: {server} answers like a Databricks workspace, but "
        f"{candidate} did not answer the anonymous probe "
        f"(HTTP {api_probe.status_code}). Some edges hide the mount from "
        "unauthenticated requests — if omnigent is hosted on this "
        f"workspace, run `databricks auth login --host {server}` and "
        "retry, or pass the full mount URL.",
        err=True,
    )
    return server


def _canonical_azure_databricks_url(server: str) -> str | None:
    """Build the canonical ``adb-`` host for an Azure custom-URL workspace.

    Azure workspaces can front a custom (vanity) URL such as
    ``https://mydomain.azuredatabricks.net``, but that edge 303-redirects an
    unauthenticated request to ``/login`` instead of answering the probe, so the
    login/host flow can't detect the Databricks posture. The canonical
    host does answer, and the ``?o=<workspace_id>`` selector already carries the
    id needed to build it.

    The ``{workspace_id % 20}`` shard is an observed regularity, not a documented
    contract: Microsoft calls the segment a random number and treats
    ``properties.workspaceUrl`` from the ARM API as authoritative. It held on
    every real workspace we could measure (170 live hosts, and probing all 20
    shards on 6 of them answers only at the mod-20 value), but callers must probe
    the result before adopting it rather than trust the arithmetic.

    :param server: A scheme-bearing server URL, e.g.
        ``"https://mydomain.azuredatabricks.net/?o=123"``.
    :returns: The URL with the canonical Azure host, or ``None`` when *server* is
        not a vanity Azure workspace URL carrying a numeric selector (AWS/GCP
        hosts, already-canonical URLs, a missing or malformed selector).
    """
    from urllib.parse import urlsplit, urlunsplit

    parsed = urlsplit(server)
    hostname = (parsed.hostname or "").lower()
    if not hostname.endswith(".azuredatabricks.net") or hostname.startswith("adb-"):
        return None
    org_id = _org_id_from_url(server)
    # ASCII-only: str.isdecimal() also accepts non-ASCII digits (e.g. Arabic-Indic
    # "٣") that int() parses too, which would synthesize a nonsensical host.
    if org_id is None or not (org_id.isascii() and org_id.isdecimal()):
        return None
    try:
        port = parsed.port
    except ValueError:
        return None  # malformed port: leave the URL for the probe to reject
    canonical_host = f"adb-{org_id}.{int(org_id) % 20}.azuredatabricks.net"
    netloc = f"{canonical_host}:{port}" if port else canonical_host
    return urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))


def _probe_root(server: str) -> str:
    """Reduce a URL to the root ``_workspace_api_server_url`` actually probes.

    That function drops the query/fragment before probing (a query-bearing base
    would push the appended path into the query, ``…/?o=123/v1/me``), so anything
    comparing against its result — or probing alongside it — has to reduce the
    same way.

    :param server: A scheme-bearing server URL.
    :returns: *server* without its query or fragment and without a trailing slash.
    """
    from urllib.parse import urlsplit, urlunsplit

    parsed = urlsplit(server.rstrip("/"))
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path, "", "")).rstrip("/")


def _databricks_root_is_usable(server: str) -> bool:
    """Report whether *server* answers a probe we know how to talk to.

    Mirrors the two acceptance conditions ``_workspace_api_server_url`` applies to
    its own root probe, so the two agree on what "this URL works" means.

    :param server: A scheme-bearing server URL; its query/fragment is dropped
        before probing, as ``_workspace_api_server_url`` does.
    :returns: True when the host answers as an omnigent server or a recognized
        Databricks login target.
    """
    import httpx as _httpx

    root = _probe_root(server)
    try:
        probe = _httpx.get(f"{root}/v1/me", headers=_client_identity_headers(), timeout=10.0)
    except _httpx.HTTPError:
        return False
    if probe.status_code == 200:
        return True
    return _databricks_workspace_login_target(root, probe) is not None


def _resolve_server_url(server: str) -> ServerUrl:
    """
    Normalize a user-supplied ``--server`` value to a :class:`ServerUrl`.

    Every ``--server`` entry point (and ``login``) needs the same
    normalization, so they all route through here: strip a trailing slash,
    default a schemeless URL to ``https`` (``http`` for loopback hosts),
    then expand a bare Databricks workspace URL — or the ``/omnigent``
    web-UI URL the user guide hands out — to the
    ``/api/2.0/omnigent`` mount.

    The ``?o=`` workspace selector is captured off the raw input (the
    expansion strips it before probing) and rides on the returned value;
    when the input carries none, the selector recorded by a previous
    ``omnigent login`` for the resolved base is used instead.

    The URL is always tried as the user gave it first. Only when that fails
    to resolve, and only for an Azure custom (vanity) workspace URL, is the
    canonical ``adb-`` host synthesized — and it is probed before
    being adopted, so a wrong guess falls back to the user's URL instead of
    stranding them on a host they never typed.

    :param server: A non-empty ``--server`` value, e.g.
        ``"example.cloud.databricks.com/omnigent"``.
    :returns: The resolved :class:`ServerUrl` — requests target its
        ``api_base`` (e.g.
        ``"https://example.cloud.databricks.com/api/2.0/omnigent"``),
        user-facing messages show its ``display`` form.
    :raises click.ClickException: If *server* is a local-server alias (empty or
        ``"local"``) rather than a URL. Callers route those to local mode before
        reaching here (see ``_is_local_server_request`` / ``_ensure_backend``);
        normalizing one would yield a nonsense target — the bare scheme
        ``"https:"`` for an empty value, or the unroutable ``https://local``.
    """
    from omnigent.conversation_browser import strip_conversation_path
    from omnigent.util.server_url import display_server_url

    if _is_local_server_request(server):
        raise click.ClickException(
            f"--server was given {server!r}, which selects a local server, where "
            "a remote URL is required. Pass `--server local` to the command you "
            "meant to run locally, or give this one a URL."
        )

    # The ``?o=`` selector lives on the raw input; the expansion below strips
    # it before probing, so capture it first. It becomes the resolved value's
    # org id (raw input wins over a stored login record).
    org_id = _org_id_from_url(server)

    def _resolved(api_base: str) -> ServerUrl:
        from omnigent.debug_logging import publish_origin_identity

        if org_id is not None:
            resolved = ServerUrl(api_base=api_base, org_id=org_id)
        else:
            resolved = ServerUrl.from_api_base(api_base)
        if resolved.is_workspace_hosted and resolved.org_id is not None:
            from omnigent.cli_auth import pin_databricks_org_id

            # Freeze explicit and saved selectors before concurrent startup can
            # observe another CLI's login, without saving unverified routing.
            pin_databricks_org_id(resolved.api_base, resolved.org_id)
        # Every remote CLI command resolves its server here, so this attributes
        # the CLI's own debug-log rows.
        publish_origin_identity(resolved.api_base)
        return resolved

    # A URL copied from the browser while a conversation is open carries the
    # SPA's ``/c/<id>`` route. The SPA catch-all answers any GET under it with
    # its HTML shell, so it probes as a healthy server and is accepted, then
    # every API call 404s. Trim it back to the base before anything probes it.
    normalized = _with_default_scheme(strip_conversation_path(server.rstrip("/")))
    expanded = _workspace_api_server_url(normalized)
    candidate = _canonical_azure_databricks_url(normalized)
    if candidate is None:
        return _resolved(expanded)  # not a vanity Azure workspace URL
    # A URL "resolved" if the expansion adopted a mount for it, or if the root
    # answers on its own. Compare against the root the expansion probed, not the
    # raw input: it drops the ?o= selector first, and that selector is what makes
    # a URL a candidate here, so comparing raw would always look like an adoption.
    if expanded != _probe_root(normalized) or _databricks_root_is_usable(normalized):
        return _resolved(expanded)
    canonical = _workspace_api_server_url(candidate)
    if canonical == _probe_root(candidate) and not _databricks_root_is_usable(candidate):
        return _resolved(expanded)  # the canonical host is no better; keep what the user typed
    # On stderr, like the expansion's notices, so machine-readable stdout stays parseable.
    click.echo(
        f"Note: {display_server_url(normalized)} did not answer as a workspace; "
        f"using its canonical host "
        f"{display_server_url(f'{canonical}?o={org_id}' if org_id else canonical)}.",
        err=True,
    )
    return _resolved(canonical)


def _databricks_workspace_login_target(server: str, probe: httpx.Response) -> str | None:
    """Return the workspace host when *server* sits behind Databricks auth.

    Recognizes the two Databricks-fronted deployment shapes from the
    unauthenticated probe alone — no hostname pattern matching, so
    custom domains work too:

    - **Databricks Apps**: the Apps edge answers with a 302 to the
      fronting workspace's OIDC authorize endpoint
      (``https://<workspace>/oidc/oauth2/v2.0/authorize?...``); the
      redirect names the workspace to authenticate against.
    - **Workspace-hosted omnigent** (e.g.
      ``https://<workspace>/api/2.0/omnigent``): the workspace API
      proxy answers 401 with ``WWW-Authenticate: Bearer
      realm="DatabricksRealm"``; the workspace is the URL's own host.

    :param server: The server URL the user is logging in to, e.g.
        ``"https://myapp-123.aws.databricksapps.com"``.
    :param probe: The unauthenticated ``GET /v1/me`` probe response.
    :returns: The workspace host, e.g.
        ``"https://example.databricks.com"``, or ``None`` when the
        response matches neither Databricks shape.
    """
    from urllib.parse import urlparse

    if probe.status_code in (302, 303, 307):
        raw_location = probe.headers.get("location")
        if raw_location is None:
            return None
        location = urlparse(raw_location)
        if location.scheme != "https" or not location.netloc:
            return None
        if not location.path.startswith("/oidc/"):
            return None
        return f"https://{location.netloc}"

    if probe.status_code == 401:
        www_authenticate = probe.headers.get("www-authenticate")
        if www_authenticate and "databricksrealm" in www_authenticate.lower():
            parsed = urlparse(server)
            if parsed.scheme == "https" and parsed.netloc:
                return f"https://{parsed.netloc}"

    return None


def _host_with_org(workspace_host: str, org_id: str | None) -> str:
    """Append the ``?o=<org>`` workspace selector to *workspace_host*.

    ``databricks auth login --host https://<ws>/?o=<org>`` makes the CLI
    record ``workspace_id`` in the profile and bind the grant to that
    workspace; without it the grant is account-scoped and the workspace
    rejects it (HTTP 403). Returns *workspace_host* unchanged when no org
    id is known, so single-workspace hosts are untouched.

    :param workspace_host: The workspace host, e.g.
        ``"https://example.databricks.com"``.
    :param org_id: The workspace id from :func:`_org_id_from_url`, or
        ``None``.
    :returns: ``"https://<ws>/?o=<org>"`` when *org_id* is set, else
        *workspace_host*.
    """
    if not org_id:
        return workspace_host
    # Encode (not interpolate) so a value with ``&``/``=`` can't inject extra
    # query params onto the ``--host`` URL; keep the ``/?o=`` slash the CLI wants.
    from urllib.parse import urlencode, urlsplit, urlunsplit

    parsed = urlsplit(workspace_host.rstrip("/"))
    return urlunsplit(
        (parsed.scheme, parsed.netloc, parsed.path or "/", urlencode({"o": org_id}), "")
    )


def _databricks_default_workspace_id(workspace_host: str) -> str | None:
    """Return the workspace id the Databricks CLI recorded for *workspace_host*.

    Thin, mockable wrapper over
    :func:`omnigent.inner.databricks_executor.databrickscfg_workspace_id_for_host`.
    An account-fronting login carries no ``?o=`` selector, yet the CLI resolves a
    workspace during login and records its id; the account token routes to it
    once that id is replayed as ``?o=``. Inheriting it lets the login succeed
    without the user restating a workspace the CLI already chose.

    :param workspace_host: The workspace host, e.g.
        ``"https://example.databricks.com"``.
    :returns: The recorded workspace id, or ``None`` when none is recorded.
    """
    from omnigent.inner.databricks_executor import databrickscfg_workspace_id_for_host

    return databrickscfg_workspace_id_for_host(workspace_host)


def _workspace_hosted_profile_org_id(
    server: str,
    workspace_host: str,
    profile_name: str | None = None,
) -> str | None:
    """Return the CLI-recorded workspace id for workspace-hosted Omnigent."""
    from omnigent.util.server_url import is_workspace_hosted_url

    if not is_workspace_hosted_url(server):
        return None
    if profile_name:
        from omnigent.inner.databricks_executor import databrickscfg_workspace_id_for_profile

        return databrickscfg_workspace_id_for_profile(profile_name)
    return _databricks_default_workspace_id(workspace_host)


def _databricks_host_needs_org_selector(workspace_host: str) -> bool:
    """Whether *workspace_host* fronts many workspaces and needs a ``?o=`` selector.

    Reads the host's unauthenticated ``/.well-known/databricks-config`` discovery
    document. A host acting as an account (many workspaces under one hostname)
    reports an ``account_id`` but no ``workspace_id``; a single workspace reports
    its own ``workspace_id``. Such a login carries no ``?o=<workspace-id>``
    selector, so we gate the inherit-the-CLI-selected-workspace path on this,
    leaving genuine single-workspace mounts untouched.

    :param workspace_host: The workspace host, e.g.
        ``"https://example.databricks.com"``.
    :returns: ``True`` only when the metadata positively identifies an
        account-acting host. Any fetch/parse failure — or inconclusive
        metadata (older regional hosts report neither id) — returns ``False``
        so a discovery outage never changes an otherwise-valid login.
    """
    try:
        from databricks.sdk.oauth import get_host_metadata

        meta = get_host_metadata(workspace_host)
    except Exception:  # noqa: BLE001 - any discovery failure means "can't tell"; never block login on it
        return False
    return not meta.workspace_id and bool(meta.account_id)


def _databricks_login(server: str, workspace_host: str, org_id: str | None = None) -> None:
    """Log in to a Databricks-fronted Omnigent server.

    Covers both Databricks Apps deployments and workspace-hosted
    omnigent (``https://<workspace>/api/2.0/omnigent``). Reuses an
    existing host-keyed Databricks CLI OAuth grant when one resolves;
    otherwise runs ``databricks auth login --host <workspace>``
    (browser flow). The minted token is verified against the server
    before anything is stored; a *cached* grant that fails
    verification (e.g. a stale token-cache entry minted for a
    different workspace) triggers one fresh browser login and a
    re-verify before failing loud. On success, a pointer record is
    stored in ``~/.omnigent/auth_tokens.json`` — no profile name is
    created or consulted anywhere.

    :param server: The server URL, e.g.
        ``"https://myapp-123.aws.databricksapps.com"``.
    :param workspace_host: The Databricks workspace to authenticate
        against, e.g. ``"https://example.databricks.com"``.
    :param org_id: The ``?o=`` workspace selector from the login URL
        (see :func:`_org_id_from_url`). When set, the login binds the
        grant to this workspace and the verify request routes to it —
        needed where the bare host is the account, not a workspace.
    :raises click.ClickException: When the ``databricks`` extra or CLI
        binary is missing, the workspace login fails, or the server
        rejects the workspace token.
    """
    from omnigent.onboarding.databricks_config import (
        DATABRICKS_EXTRA_INSTALL_HINT,
        databricks_sdk_installed,
    )

    if not databricks_sdk_installed():
        raise click.ClickException(
            "Logging in to a Databricks-fronted server (a Databricks App or "
            "workspace-hosted omnigent) requires the `databricks` extra "
            f"(databricks-sdk is not installed). Reinstall with:\n  "
            f"{DATABRICKS_EXTRA_INSTALL_HINT}"
        )

    from omnigent.cli_auth import is_workspace_hosted_url, pin_databricks_org_id
    from omnigent.inner.databricks_executor import _forget_remembered_profile

    auth_info = _databricks_workspace_auth_info(workspace_host, org_id)
    if org_id is None and auth_info is not None:
        org_id = _workspace_hosted_profile_org_id(server, workspace_host, auth_info.profile_name)

    # User-facing: the display form (workspace /omnigent URL with ?o= when
    # known) — the API mount is an implementation detail.
    display = ServerUrl(api_base=server, org_id=org_id).display
    click.echo(f"{display} authenticates via the Databricks workspace {workspace_host}.")

    # An account-fronting workspace mount serves many workspaces under one host,
    # so the login URL carries no ?o= selector — but the Databricks CLI still
    # resolves a workspace during login. Recognize that shape (from discovery
    # metadata) so the resolved workspace can be inherited below instead of
    # failing on the bare account host, which answers 503/403.
    account_host_without_selector = (
        org_id is None
        and is_workspace_hosted_url(server)
        and _databricks_host_needs_org_selector(workspace_host)
    )

    token = auth_info.token if auth_info is not None else None
    fresh_login_done = False
    if token is None:
        auth_info = _login_and_mint_workspace_auth_info(workspace_host, org_id)
        token = auth_info.token
        fresh_login_done = True
        if org_id is None:
            org_id = _workspace_hosted_profile_org_id(
                server, workspace_host, auth_info.profile_name
            )

    # Inherit the workspace the CLI selected: the browser login (or a prior one)
    # auto-selected a workspace and recorded its id in the profile; replaying it
    # as ?o= routes the account token to that workspace. Without it the login
    # would fail on an account host it could have completed unattended.
    if org_id is None and (account_host_without_selector or is_workspace_hosted_url(server)):
        org_id = _databricks_default_workspace_id(workspace_host)
        if org_id:
            click.echo(f"Routing to workspace {org_id}, selected during the Databricks login.")
            display = ServerUrl(api_base=server, org_id=org_id).display

    # Verify the workspace token actually gets through the edge to THIS
    # server (the user may lack access to it), and learn our identity
    # for the success message.
    verify = _verify_databricks_server_token(server, token, org_id)
    if verify.status_code != 200 and not fresh_login_done:
        # A cached grant can be stale or minted for a different
        # workspace (the CLI token cache is host-keyed but not
        # validated against the issuer). One fresh browser login
        # replaces the bad cache entry; then re-verify.
        click.echo(
            f"The cached Databricks credentials were rejected by {display} "
            f"(HTTP {verify.status_code}) — refreshing the workspace login."
        )
        # Mint after the login in the default profile order, not the refused one first.
        _forget_remembered_profile(workspace_host)
        auth_info = _login_and_mint_workspace_auth_info(workspace_host, org_id)
        token = auth_info.token
        if org_id is None:
            org_id = _workspace_hosted_profile_org_id(
                server, workspace_host, auth_info.profile_name
            )
            if org_id:
                display = ServerUrl(api_base=server, org_id=org_id).display
        verify = _verify_databricks_server_token(server, token, org_id)
    if verify.status_code != 200:
        raise click.ClickException(
            f"{workspace_host} accepted the login, but {display} rejected the token "
            f"(HTTP {verify.status_code}). Check that your user has access to this app."
        )
    org_id = _verified_databricks_org_id(verify, org_id)
    if is_workspace_hosted_url(server):
        pin_databricks_org_id(server, org_id)
    if auth_info is not None:
        _keep_verified_workspace_auth(server, workspace_host, auth_info)
    user_id: str | None = None
    with contextlib.suppress(ValueError):
        raw_user = verify.json().get("user_id")
        user_id = raw_user if isinstance(raw_user, str) else None

    from omnigent.cli_auth import store_databricks_auth

    store_databricks_auth(
        server,
        workspace_host,
        user_id=user_id,
        org_id=org_id,
    )
    who = f" as {user_id}" if user_id else ""
    click.echo(
        f"Logged in{who}. Commands targeting {display} now mint workspace tokens automatically."
    )


def _login_and_mint_workspace_token(workspace_host: str, org_id: str | None = None) -> str:
    """Run the browser login for a workspace and mint a bearer from it.

    :param workspace_host: The workspace host, e.g.
        ``"https://example.databricks.com"``.
    :param org_id: The ``?o=`` workspace selector (see
        :func:`_org_id_from_url`); passed to the browser login so the
        minted grant is bound to the workspace.
    :returns: A fresh bearer token for the workspace.
    :raises click.ClickException: When the Databricks CLI binary is
        missing, the login exits non-zero, or no token resolves after
        a successful login.
    """
    return _login_and_mint_workspace_auth_info(workspace_host, org_id).token


def _login_and_mint_workspace_auth_info(
    workspace_host: str, org_id: str | None = None
) -> _DatabricksWorkspaceAuthInfo:
    """Run the browser login and return the selected workspace auth info."""
    _run_databricks_browser_login(workspace_host, org_id)
    auth_info = _databricks_workspace_auth_info(workspace_host, org_id)
    if auth_info is None:
        raise click.ClickException(
            f"Workspace login completed but no token resolves for {workspace_host}. "
            f"Run `databricks auth token --host {workspace_host}` to debug."
        )
    return auth_info


def _run_databricks_browser_login(workspace_host: str, org_id: str | None = None) -> None:
    """Run ``databricks auth login --host <workspace>`` (browser flow).

    :param workspace_host: The workspace host, e.g.
        ``"https://example.databricks.com"``.
    :param org_id: The ``?o=`` workspace selector (see
        :func:`_org_id_from_url`). When set, ``?o=<org_id>`` is appended
        to ``--host`` so the CLI records ``workspace_id`` and binds the
        grant to that workspace (else the grant is account-scoped and
        the workspace rejects it).
    :raises click.ClickException: When the Databricks CLI binary is
        missing or the login exits non-zero.

    The login writes to a ``.databrickscfg`` profile named after the
    workspace's first DNS label (e.g. ``acme`` for
    ``acme.cloud.databricks.com``), keeping distinct workspaces off the
    shared ``DEFAULT`` profile. The OAuth grant itself stays host-keyed,
    so :func:`_databricks_workspace_token` still resolves it by host.
    """
    databricks_bin = shutil.which("databricks")
    if databricks_bin is None:
        from omnigent.cli_diagnostics import SUPPRESS_RECOVERY_HINT_ATTR

        exc = click.ClickException(
            "Databricks CLI not found on PATH. Install it, then retry this command.\n"
            "https://docs.databricks.com/dev-tools/cli/install.html"
        )
        setattr(exc, SUPPRESS_RECOVERY_HINT_ATTR, True)
        raise exc
    login_host = _host_with_org(workspace_host, org_id)
    # Pin the grant to a profile named for the workspace's first DNS label so
    # distinct workspaces don't clobber each other under the CLI's ``DEFAULT``.
    from urllib.parse import urlsplit

    split = urlsplit(workspace_host.rstrip("/"))
    host = split.hostname or split.netloc or split.path
    profile = host.split(".")[0]
    click.echo(f"Opening browser to log in to {login_host} (profile {profile}) ...")
    result = subprocess.run(
        [databricks_bin, "auth", "login", "--host", login_host, "--profile", profile],
        check=False,
    )
    if result.returncode != 0:
        raise click.ClickException(
            f"`databricks auth login --host {login_host} --profile {profile}` failed "
            f"(exit {result.returncode}). If the workspace is unreachable from "
            "this machine (VPN / IP access lists), resolve that and retry."
        )


def _verify_databricks_server_token(
    server: str, token: str, org_id: str | None = None
) -> httpx.Response:
    """Probe ``GET /v1/me`` on *server* with a workspace bearer.

    :param server: The server URL, e.g.
        ``"https://myapp-123.aws.databricksapps.com"``.
    :param token: The workspace bearer token to present.
    :param org_id: The ``?o=`` workspace selector (see
        :func:`_org_id_from_url`). When set, the probe carries
        ``?o=<org_id>`` so the request routes to the workspace rather
        than defaulting to the account (which answers HTTP 503).
    :returns: The probe response (200 means the token is accepted and
        the body carries ``user_id``).
    :raises click.ClickException: When the server is unreachable.
    """
    import httpx as _httpx

    try:
        return _httpx.get(
            f"{server}/v1/me",
            headers={**_client_identity_headers(), "Authorization": f"Bearer {token}"},
            params={"o": org_id} if org_id else None,
            timeout=10.0,
        )
    except _httpx.HTTPError as exc:
        raise click.ClickException(
            f"Could not reach {server}/v1/me to verify login: {exc}"
        ) from exc


@dataclass(frozen=True)
class _DatabricksWorkspaceAuthInfo:
    token: str
    profile_name: str | None
    # The auth that minted *token*, kept so later clients can reuse it once the
    # server accepts the token.
    auth: _DatabricksBearerAuth | None = None


def _databricks_workspace_auth_info(
    workspace_host: str, org_id: str | None = None
) -> _DatabricksWorkspaceAuthInfo | None:
    """Mint a bearer and remember the Databricks profile that supplied it.

    :param workspace_host: The workspace host, e.g. ``"https://ws.databricks.com"``.
    :param org_id: The ``?o=`` workspace the bearer is for, e.g. ``"123"``; a
        profile pinned to it is preferred on a host that fronts several.
    """
    from omnigent.inner.databricks_executor import (
        DatabricksAuthError,
        _resolve_databricks_auth,
    )

    try:
        auth, _host = _resolve_databricks_auth(host=workspace_host, workspace_id=org_id)
        token = auth.current_token()
    except (DatabricksAuthError, ImportError, ValueError):
        return None
    if not token:
        return None
    return _DatabricksWorkspaceAuthInfo(token=token, profile_name=auth.profile_name, auth=auth)


def _keep_verified_workspace_auth(
    server: str, workspace_host: str, auth_info: _DatabricksWorkspaceAuthInfo
) -> None:
    """Reuse the credential *server* just accepted, in this process and the next.

    Later clients in this process take it from the shared token source instead
    of resolving again, and later processes try its profile first.

    :param server: The server that accepted ``auth_info.token``.
    :param workspace_host: The workspace the token was minted for, e.g.
        ``"https://example.databricks.com"``.
    :param auth_info: The accepted credential.
    """
    from omnigent.chat import _adopt_verified_credential
    from omnigent.inner.databricks_executor import _remember_profile

    if auth_info.profile_name:
        _remember_profile(workspace_host, auth_info.profile_name)
    if auth_info.auth is not None:
        _adopt_verified_credential(server, auth_info.auth)


def _databricks_workspace_token(workspace_host: str) -> str | None:
    """Mint a bearer for a workspace from the host-keyed OAuth cache.

    :param workspace_host: The workspace host, e.g.
        ``"https://example.databricks.com"``.
    :returns: A bearer token, or ``None`` when no cached grant
        resolves (the caller should run ``databricks auth login``).
    """
    info = _databricks_workspace_auth_info(workspace_host)
    return info.token if info is not None else None


def _remember_default_server(server: str) -> None:
    """
    Persist *server* as the user-level default after a successful login.

    A bare ``omnigent`` (which starts the host) and ``omnigent host`` fall
    back to the configured ``server`` key when no ``--server`` is passed (see
    :func:`start` and :func:`host`). Without this, a user who runs
    ``omnigent login <server>`` and then bare ``omnigent`` is still routed
    at whatever default ``setup`` baked in — the confusing "I just logged
    in, yet I'm asked to log in again to a different server" path.
    Recording the just-logged-in server as the default closes that gap.

    Any existing default is overwritten: targeting more than one server is
    rare, and the server the user most recently logged in to is the best
    available signal of intent.

    :param server: Normalized API base URL the login succeeded against, e.g.
        ``"https://example.databricks.com/api/2.0/omnigent"``. Stored as-is
        (the wire form); the confirmation shows the display form.
    """
    from omnigent.util.server_url import display_server_url

    _save_global_config({"server": server})
    click.echo(f"Set {display_server_url(server)} as your default server.")


@cli.command("login")
@click.argument("server_url")
def login(server_url: str) -> None:
    """Authenticate with a remote Omnigent server.

    Probes the server's auth mode and runs the matching flow:

    \b
    - accounts mode: prompts for username + password (no browser
      needed), POSTs ``/auth/login``, stores the session JWT in
      ``~/.omnigent/auth_tokens.json`` keyed by server URL.
    - OIDC mode: opens the browser, polls the CLI ticket endpoint,
      stores the session JWT when the browser flow completes.
    - header mode: no login needed (proxy injects identity); we
      print a hint and exit successfully.
    - Databricks-fronted (a Databricks App, or omnigent hosted on
      a workspace API path): detected from the probe response — we
      log in to the workspace via ``databricks auth login --host
      <workspace>`` (browser) and store a pointer record so later
      commands mint fresh workspace tokens automatically. Requires
      the ``databricks`` extra.

    Subsequent ``omnigent run --server <url>`` commands then
    use the stored token via the runner / host-tunnel auth chain. A
    successful login also records the server as the user-level default
    (the ``server`` key in ``~/.omnigent/config.yaml``), so a bare
    ``omnigent`` afterwards targets it instead of whatever default
    ``setup`` baked in.

    \b
    Example:
      omnigent login http://localhost:6767
      omnigent login example.cloud.databricks.com/omnigent  # https:// assumed
      omnigent          # connects to the server just logged in to

    :param server_url: The remote server URL, e.g.
        ``"http://localhost:6767"``. A missing scheme defaults to
        ``https://`` (``http://`` for loopback hosts), and the workspace
        web-UI URL (``<ws>/omnigent``) is accepted alongside the bare
        workspace root.
    """
    import httpx as _httpx

    resolved = _resolve_server_url(server_url)
    server = resolved.api_base
    # The ``?o=`` selector rides on the resolved value (read off the raw
    # input; normalization strips the query when expanding to the API mount).
    org_id = resolved.org_id

    # ── Step 0: Probe the server's auth mode. ──────────────────
    # /v1/me returns a JSON ``login_url`` on 401 — "/login" for
    # accounts, "/auth/login" for OIDC, and no login_url at all
    # for header mode. A 302 to a workspace OAuth page (Databricks
    # Apps) or a 401 with a DatabricksRealm challenge (workspace-
    # hosted omnigent) means Databricks fronts the server. This
    # lets one CLI command handle every posture without a flag.
    try:
        probe = _httpx.get(
            f"{server}/v1/me",
            params={"o": org_id} if org_id else None,
            headers=_client_identity_headers(),
            timeout=10.0,
            trust_env=_trust_env_for(server),
        )
    except _httpx.HTTPError as exc:
        raise click.ClickException(
            f"Could not reach {server}/v1/me: {exc}\nIs the server running?"
        ) from exc

    databricks_workspace = _databricks_workspace_login_target(server, probe)
    if databricks_workspace is not None:
        _databricks_login(server, databricks_workspace, org_id=org_id)
        _remember_default_server(server)
        return

    detected_login_url: str | None = None
    if probe.status_code == 401:
        import contextlib as _contextlib

        # 401 with non-JSON body — probably not an Omnigent server.
        # Suppress: we fall through to the OIDC path below which has
        # its own clearer error message.
        with _contextlib.suppress(ValueError):
            detected_login_url = probe.json().get("login_url")
    elif probe.status_code == 200:
        org_id = _verified_databricks_org_id(probe, org_id)
        if org_id and resolved.is_workspace_hosted:
            _persist_databricks_org_id(server, org_id)
        # Header mode (or already authenticated). Tell the user
        # they don't need to log in and exit cleanly.
        click.echo(
            f"{server} is in header-auth mode — no login needed. "
            "The proxy in front of it injects your identity on every "
            "request."
        )
        _remember_default_server(server)
        return

    if detected_login_url == "/login":
        _accounts_login(server)
        _remember_default_server(server)
        return

    if probe.status_code != 401:
        # Not an Omnigent auth answer (an env proxy's block page, a gateway
        # error): falling into the OIDC ticket flow would blame the wrong
        # endpoint, so fail on the probe itself.
        raise click.ClickException(
            f"Unexpected response from {server}/v1/me: HTTP {probe.status_code}. "
            "This is not an Omnigent auth answer; the server may be erroring, "
            "or something other than the server may have replied."
            f"{_proxy_interference_hint(server)}"
        )

    # Fall through: OIDC mode (or a 401 without a recognized login_url —
    # older OIDC servers and auth middlewares answer 401 without the JSON
    # ``login_url`` payload, so the ticket flow stays the compatibility
    # path for any 401 and its endpoint's error message guides the user).
    import webbrowser

    from omnigent.cli_auth import store_token

    # Step 1: Request a CLI login ticket.
    code_verifier = secrets.token_urlsafe(48)
    code_challenge = (
        base64.urlsafe_b64encode(hashlib.sha256(code_verifier.encode("ascii")).digest())
        .rstrip(b"=")
        .decode("ascii")
    )
    try:
        resp = _httpx.post(
            f"{server}/auth/cli-login",
            json={"code_challenge": code_challenge, "code_challenge_method": "S256"},
            headers=_client_identity_headers(),
            timeout=10.0,
            trust_env=_trust_env_for(server),
        )
    except _httpx.HTTPError as exc:
        raise click.ClickException(
            f"Could not reach {server}/auth/cli-login: {exc}\n"
            f"Is the server running with OMNIGENT_AUTH_PROVIDER=oidc?"
            f"{_proxy_interference_hint(server)}"
        ) from exc
    if resp.status_code == 400:
        try:
            error = resp.json().get("error")
        except (ValueError, AttributeError):
            error = None
        raise click.ClickException(
            error if isinstance(error, str) else "Could not start CLI login."
        )
    try:
        resp.raise_for_status()
    except _httpx.HTTPError as exc:
        raise click.ClickException(
            f"Could not start CLI login: {exc}\n"
            f"Is the server running with OMNIGENT_AUTH_PROVIDER=oidc?"
            f"{_proxy_interference_hint(server)}"
        ) from exc

    data = resp.json()
    ticket = data["ticket"]
    login_url = f"{server}{data['login_url']}"

    # Step 2: Open the browser.
    click.echo(f"Opening browser for login: {login_url}")
    if data.get("user_code"):
        click.echo(f"Confirm this code in the browser: {data['user_code']}")
    click.echo("Waiting for authentication...")
    webbrowser.open(login_url)

    # Step 3: Poll until the ticket is fulfilled or expired.
    poll_url = f"{server}/auth/cli-poll"
    import time as _time

    deadline = _time.time() + _CLI_LOGIN_TIMEOUT_SECONDS
    while _time.time() < deadline:
        _time.sleep(2)
        try:
            poll_resp = _httpx.get(
                poll_url,
                params={"ticket": ticket},
                headers={**_client_identity_headers(), "X-Omnigent-Code-Verifier": code_verifier},
                timeout=10.0,
                trust_env=_trust_env_for(server),
            )
        except _httpx.HTTPError:
            continue

        if poll_resp.status_code == 202:
            # Still pending.
            continue
        if poll_resp.status_code == 200:
            result = poll_resp.json()
            token = result["token"]
            user_id = result["user_id"]
            expires_in = result.get("expires_in", 8 * 3600)
            store_token(
                server_url=server,
                token=token,
                user_id=user_id,
                expires_at=_time.time() + expires_in,
                # Login-issued refresh grant (newer servers) — lets the
                # host/CLI renew past session expiry unattended.
                refresh_token=result.get("refresh_token"),
            )
            click.echo(f"Logged in as {user_id}")
            _remember_default_server(server)
            return
        if poll_resp.status_code in (400, 403, 410):
            try:
                error = poll_resp.json().get("error")
            except (ValueError, AttributeError):
                error = None
            raise click.ClickException(
                error
                if isinstance(error, str)
                else "Login ticket expired or was rejected. Please try again."
            )
        raise click.ClickException("Login ticket expired or was rejected. Please try again.")

    raise click.ClickException(
        "Login timed out — the browser flow was not completed "
        f"within {_CLI_LOGIN_TIMEOUT_SECONDS} seconds."
    )


_CLI_LOGIN_TIMEOUT_SECONDS = 300  # 5 minutes

# The proxy env vars httpx consults for each target scheme: only the
# matching scheme's proxy (or the scheme-agnostic ALL_PROXY) can route a
# request, so a hint must never blame e.g. HTTPS_PROXY for an http:// target.
_PROXY_ENV_VARS_BY_SCHEME = {
    "http": ("HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"),
    "https": ("HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"),
}


def _proxy_interference_hint(base_url: str) -> str:
    """A NO_PROXY hint when an env-configured proxy could answer for *base_url*.

    Tracks httpx's actual routing: only proxy variables that apply to the
    target's scheme count, and ``NO_PROXY`` entries — bare hostnames or
    port-qualified ``host:port`` forms — that exclude the target suppress
    the hint.

    :param base_url: Server base URL, e.g. ``"http://omni.internal:6767"``.
    :returns: A newline-prefixed hint, or ``""`` when no env proxy applies.
    """
    if not _trust_env_for(base_url):
        return ""
    from urllib.parse import urlsplit

    parts = urlsplit(base_url)
    scheme = (parts.scheme or "http").lower()
    relevant_vars = _PROXY_ENV_VARS_BY_SCHEME.get(scheme, ("ALL_PROXY", "all_proxy"))
    if not any(os.environ.get(var) for var in relevant_vars):
        return ""
    # Runtime-only stdlib helper (present in CPython, absent from typeshed);
    # it implements the NO_PROXY list matching we need here.
    from urllib.request import proxy_bypass_environment  # type: ignore[missing-module-attribute]

    # NO_PROXY may already exclude this host (as a bare hostname or a
    # port-qualified host:port entry, both of which httpx honors), in which
    # case the answer really came from the server and blaming a proxy would
    # misdirect. Pass host:port only when the URL carries an explicit port,
    # mirroring httpx's port matching.
    host = parts.hostname
    bypass_target = f"{host}:{parts.port}" if host and parts.port else host
    if bypass_target and proxy_bypass_environment(bypass_target):
        return ""
    return (
        "\nA proxy from your environment (HTTP_PROXY/HTTPS_PROXY) may be "
        "answering instead of the server; add the server host to NO_PROXY "
        "to bypass it."
    )


def _accounts_login(server: str) -> None:
    """Run the accounts-mode login flow: prompt + POST /auth/login.

    No browser, no polling — accounts auth is username + password,
    we just collect them, send them, and store the returned JWT.

    Three failure paths surface as ClickExceptions so the click
    error formatter renders them consistently with the rest of
    the CLI:

    - Network failure on /auth/login → connection error.
    - 401 from /auth/login → "invalid username or password"
      (the server's generic message — we don't reveal whether
      the username was unknown or the password was wrong).
    - 5xx → "server error".

    On success, the session JWT goes to
    ``~/.omnigent/auth_tokens.json`` via the existing
    :func:`omnigent.cli_auth.store_token`. From there both
    ``omnigent run`` and ``omnigent host`` pick it up
    automatically when they call ``--server <url>``.
    """
    import httpx as _httpx

    from omnigent.cli_auth import store_token

    click.echo(f"Signing in to {server} (accounts auth).")
    # `admin` is the bootstrap username; prefill to match what
    # the web LoginPage does.
    username = click.prompt("Username", default="admin")
    password = click.prompt("Password", hide_input=True)

    try:
        resp = _httpx.post(
            f"{server}/auth/login",
            json={"username": username, "password": password, "issue_refresh": True},
            headers=_client_identity_headers(),
            timeout=10.0,
            trust_env=_trust_env_for(server),
        )
    except _httpx.HTTPError as exc:
        raise click.ClickException(f"Could not reach {server}/auth/login: {exc}") from exc

    if resp.status_code == 401:
        # Generic message — matches what the server returns and
        # what the web form shows. Don't echo the username back
        # in case the terminal is being recorded / shared.
        raise click.ClickException("Invalid username or password.")
    if resp.status_code >= 500:
        raise click.ClickException("Server error during login. Try again in a moment.")
    if not resp.is_success:
        raise click.ClickException(f"Login failed ({resp.status_code}): {resp.text[:200]}")

    body = resp.json()
    token = body["token"]
    user_id = body["user"]["id"]
    expires_in = body.get("expires_in", 8 * 3600)

    import time as _time

    store_token(
        server_url=server,
        token=token,
        user_id=user_id,
        expires_at=_time.time() + expires_in,
        refresh_token=body.get("refresh_token"),
    )
    click.echo(f"Logged in as {user_id}.")


# Direction codes used by ``pane-split`` and ``pane-picker``.
# ``"v"`` = vertical split (new pane stacked below; tmux ``-v``).
# ``"h"`` = horizontal split (new pane side-by-side; tmux ``-h``).
# ``"w"`` = new window/tab (tmux ``new-window``).
_PANE_SPLIT_DIRECTIONS = ("v", "h", "w")


@cli.command("pane-split", hidden=True)
@click.option("-v", "direction", flag_value="v", help="Vertical split (new pane below)")
@click.option(
    "-h",
    "direction",
    flag_value="h",
    help="Horizontal split (new pane to the right)",
)
@click.option("-w", "direction", flag_value="w", help="New window/tab")
@click.option(
    "-p",
    "--parent-pane",
    "parent_pane",
    required=True,
    help="Tmux pane id of the parent omnigent pane (e.g. '%0'). "
    "Forwarded by the wrapped key-binding via #{pane_id}.",
)
def pane_split(direction: str | None, parent_pane: str) -> None:
    """
    Split the parent omnigent pane and run the chooser in the new pane.

    Internal subcommand invoked by the tmux key-binding wrappers
    installed by ``omnigent.repl._tmux_pane``. The wrapper fires
    ``run-shell 'omnigent pane-split -<v|h|w> -p #{pane_id}'`` when
    the user presses their split key while focused on an omnigent
    pane; tmux substitutes ``#{pane_id}`` to the focused pane's id
    and we exec the right ``tmux split-window`` / ``new-window``
    invocation pointing at ``omnigent pane-picker``.

    :param direction: One of ``v`` / ``h`` / ``w``. Required.
    :param parent_pane: The omnigent pane id, e.g. ``%0``. Required.
    """
    import shlex

    from omnigent.repl._tmux_pane import _resolve_omnigent_argv

    if direction not in _PANE_SPLIT_DIRECTIONS:
        raise click.ClickException("pane-split requires exactly one of -v, -h, or -w")
    # The new pane runs ``omnigent pane-picker`` which reads the
    # parent's pane options and exec's into the chosen agent run.
    # We pass the parent pane id explicitly because the new pane's
    # ``$TMUX_PANE`` will be the new pane, not the parent.
    #
    # tmux's ``split-window`` / ``new-window`` spawns the new
    # pane's initial command via ``/bin/sh -c``, and that shell
    # inherits the tmux server's PATH — which typically does NOT
    # include the venv ``bin/`` where ``omnigent`` lives.
    # ``_resolve_omnigent_argv`` returns either an absolute
    # path to the binary (preferred) or ``[python, "-m",
    # "omnigent.cli"]`` as a fallback that always works.
    picker_argv = [
        *_resolve_omnigent_argv(),
        "pane-picker",
        "--parent-pane",
        parent_pane,
    ]
    picker_cmd = " ".join(shlex.quote(p) for p in picker_argv)
    # Resolve the parent pane's working directory so the new pane inherits
    # the same cwd. Without this, tmux's ``split-window`` / ``new-window``
    # defaults to the tmux server's cwd (often the user's HOME), which
    # means relative agent paths in the parent's launch argv (e.g.
    # ``examples/databricks_coding_agent.yaml``) don't resolve in
    # the new pane and the spawned REPL exits with "agent path
    # not found" within seconds.
    parent_cwd = subprocess.run(
        ["tmux", "display-message", "-p", "-t", parent_pane, "-F", "#{pane_current_path}"],
        capture_output=True,
        text=True,
        check=False,
    ).stdout.strip()
    # Not passed as ``-c``: tmux expands formats in it, so a directory name such as ``#(cmd)``
    # would run as a tmux job. A command client with no session gives new panes its own cwd.
    if parent_cwd:
        with contextlib.suppress(OSError):
            os.chdir(parent_cwd)
    if direction == "v":
        argv = ["tmux", "split-window", "-v", "-t", parent_pane, picker_cmd]
    elif direction == "h":
        argv = ["tmux", "split-window", "-h", "-t", parent_pane, picker_cmd]
    else:  # "w"
        argv = ["tmux", "new-window", picker_cmd]
    os.execvp("tmux", argv)


@cli.command("pane-picker", hidden=True)
@click.option(
    "--parent-pane",
    "parent_pane",
    required=True,
    help="Tmux pane id of the parent omnigent pane (e.g. '%0'). "
    "Used to read launch context (agent name, launch argv, server URL) "
    "from custom pane options the parent set via "
    "``omnigent.repl._tmux_pane.register_pane``.",
)
def pane_picker(parent_pane: str) -> None:
    """
    Launch a fresh REPL conversation in the current new pane.

    Internal subcommand. The new tmux pane (created by
    ``omnigent pane-split``) execs this command, which:

    1. Reads the parent omnigent pane's ``@omnigent-launch-argv``
       and friends.
    2. ``os.execvp``\\s the parent's launch argv to spawn a new
       REPL against the same agent in this pane.

    v1 has exactly one path: "new conversation with the same
    agent". A chooser dialog (sub-agent listing, "continue
    sub-agent X", etc.) lands in Phase 2 — see
    ``designs/REPL_TMUX_PANE_SPLIT.md``. With only one option,
    a chooser is friction; we just exec.

    :param parent_pane: The parent omnigent pane id, e.g. ``%0``.
    """
    import json

    from omnigent.repl._tmux_pane import (
        OPT_LAUNCH_ARGV,
        read_pane_option,
    )

    launch_argv_json = read_pane_option(parent_pane, OPT_LAUNCH_ARGV)
    if not launch_argv_json:
        click.echo(
            f"error: parent pane {parent_pane} has no omnigent context "
            f"(missing {OPT_LAUNCH_ARGV} option). Cannot launch sibling REPL.",
            err=True,
        )
        sys.exit(1)
    try:
        launch_argv = json.loads(launch_argv_json)
    except json.JSONDecodeError as exc:
        click.echo(
            f"error: parent pane {parent_pane}'s {OPT_LAUNCH_ARGV} option "
            f"is not valid JSON: {exc}",
            err=True,
        )
        sys.exit(1)
    if not isinstance(launch_argv, list) or not launch_argv:
        click.echo(
            f"error: parent pane {parent_pane}'s launch argv is empty or "
            f"not a list — cannot reconstruct a launch command.",
            err=True,
        )
        sys.exit(1)

    # Strip resume-related flags from the parent's argv so the new
    # pane starts a FRESH conversation instead of trying to resume
    # the parent's. The parent may have been launched with
    # ``--resume`` (bare picker), ``--resume <id>`` (specific
    # conversation pin), or ``--continue`` (latest-conv shortcut);
    # replaying them in the new pane would re-open the parent's
    # conversation, defeating the point of a sibling pane. Legacy
    # ``--session <id>`` is also handled here so pre-consolidation
    # parent argvs still sanitize cleanly.
    fresh_argv = _strip_resume_flags(launch_argv)
    # Same treatment for ``-p`` / ``--prompt`` and ``--system-prompt``:
    # the parent's auto-prompt was for THAT conversation; we don't
    # want the new pane to silently re-send it.
    fresh_argv = _strip_one_shot_flags(fresh_argv)
    os.execvp(fresh_argv[0], fresh_argv)


# Pure boolean resume flags: presence drops one token.
# ``-c`` is the short form of ``--continue`` (resume most-recent).
_RESUME_BOOLEAN_FLAGS = frozenset({"--continue", "-c"})

# Resume flags with an optional value: ``--resume`` / ``-r`` may
# appear bare (interactive picker) OR with a conversation id
# (``--resume conv_abc``). We peek at the next token to decide
# whether to drop one or two tokens. Legacy ``--session`` / ``-s``
# remain here so an argv saved by a pre-consolidation client can
# still be sanitized cleanly — newly-saved argvs won't contain them.
_RESUME_OPTIONAL_VALUE_FLAGS = frozenset({"--resume", "-r", "--session", "-s"})

# One-shot flags whose value is bound to a specific conversation
# (the parent's first user message) and thus shouldn't be replayed
# verbatim in a sibling pane. Same valued-flag shape as resume.
_ONE_SHOT_VALUED_FLAGS = frozenset({"-p", "--prompt", "--system-prompt"})


def _strip_resume_flags(argv: list[str]) -> list[str]:
    """
    Return *argv* with all resume-related flags removed.

    Handles three flag shapes:

    - Boolean-only flags (``--continue`` / ``-c``): drop the single
      token.
    - Optional-value flags (``--resume`` / ``-r``, plus the legacy
      ``--session`` / ``-s``): if followed by a non-flag token, drop
      both; otherwise drop just the flag.
    - Long-form ``--key=value`` (``--resume=<id>`` /
      ``--session=<id>``): drop the single combined token.

    :param argv: Parent's launch argv, e.g.
        ``["python", "-m", "omnigent.cli", "run", "agent.yaml",
        "--model", "my-model", "--resume"]``.
    :returns: The same argv with resume flags removed. Other flags
        (``--model``, ``--harness``, etc.) survive untouched.
    """
    out: list[str] = []
    skip_next = False
    for idx, token in enumerate(argv):
        if skip_next:
            skip_next = False
            continue
        if token in _RESUME_BOOLEAN_FLAGS:
            continue
        if token in _RESUME_OPTIONAL_VALUE_FLAGS:
            next_token = argv[idx + 1] if idx + 1 < len(argv) else None
            if next_token is not None and not next_token.startswith("-"):
                skip_next = True
            continue
        # ``--resume=value`` / ``--session=value`` long-form.
        if "=" in token:
            head = token.split("=", 1)[0]
            if head in _RESUME_OPTIONAL_VALUE_FLAGS:
                continue
        out.append(token)
    return out


def _strip_one_shot_flags(argv: list[str]) -> list[str]:
    """
    Return *argv* with one-shot conversation flags
    (``-p``/``--prompt``/``--system-prompt``) removed.

    Same flag-shape handling as :func:`_strip_resume_flags`. The
    parent's ``-p "do X"`` was for the parent's first user turn;
    re-applying it in a sibling pane would silently auto-send the
    same prompt, surprising the user.
    """
    out: list[str] = []
    skip_next = False
    for token in argv:
        if skip_next:
            skip_next = False
            continue
        if token in _ONE_SHOT_VALUED_FLAGS:
            skip_next = True
            continue
        if "=" in token:
            head = token.split("=", 1)[0]
            if head in _ONE_SHOT_VALUED_FLAGS:
                continue
        out.append(token)
    return out


def _bundled_agent_brain_harness(name: str) -> str | None:
    """Return the canonical brain harness of a bundled agent, or ``None``.

    Reads the brain harness (``executor.config.harness``, falling back to
    ``executor.harness`` / ``executor.type``) from the bundled agent's
    ``config.yaml`` — e.g. polly's and debby's ``claude-sdk`` brain — so
    credential fallback can target the model family the brain actually
    runs on. Mirrors :func:`_peek_default_agent_harness`'s YAML-reading
    style.

    :param name: Bundled example directory name, e.g. ``"polly"``.
    :returns: The canonical harness id, e.g. ``"claude-sdk"``, or ``None``
        when the bundle is missing/unreadable or declares no brain harness.
    """
    config_path = Path(_bundled_example_path(name)) / "config.yaml"
    if not config_path.is_file():
        return None
    try:
        raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except (OSError, UnicodeDecodeError, yaml.YAMLError):
        return None
    if not isinstance(raw, dict):
        return None
    executor = raw.get("executor")
    if not isinstance(executor, dict):
        return None
    declared: object = None
    config_block = executor.get("config")
    if isinstance(config_block, dict):
        declared = config_block.get("harness")
    if not isinstance(declared, str) or not declared:
        declared = executor.get("harness") or executor.get("type")
    if not isinstance(declared, str) or not declared:
        return None
    return canonicalize_harness(declared) or declared


def _ensure_bundled_agent_brain_credential(name: str) -> None:
    """Ensure the bundled agent's brain harness has a credential to launch with.

    Polly and Debby launch with the *first available* credential for their
    brain's model family rather than requiring a specific one to be marked
    ``default: true`` up front — so users can start without manually
    picking/configuring one. When no default provider is configured for the
    agent's brain harness, pick the first available credential serving that
    family and mark it the default so the downstream ``run`` resolves it —
    printing a notice (to stderr) since this mutates the user's config on a
    launch command, mirroring the confirmation ``setup`` / ``/model`` show.

    No-op when a default is already configured, or when no credential is
    available for the family (the harness raises its own launch error then).
    Only an explicit default (or none) is touched — an existing default is
    never overridden. Marking the first available credential the default
    mirrors :func:`_add_provider_entry`'s "a first provider just works"
    adoption (see :func:`omnigent.setup`).

    :param name: Bundled example directory name, e.g. ``"polly"``.
    """
    from omnigent.errors import OmnigentError
    from omnigent.onboarding.configure_models import family_label
    from omnigent.onboarding.detected import effective_config_with_detected
    from omnigent.onboarding.provider_config import (
        default_provider_for_harness,
        harness_family,
        load_config,
        load_providers,
        provider_families,
        set_default_provider,
    )

    brain_harness = _bundled_agent_brain_harness(name)
    if brain_harness is None:
        return
    family = harness_family(brain_harness)
    if family is None:
        return
    # Best-effort: adopting a default must never crash a launch. Any malformed
    # or unexpected config state (corrupt YAML, ambiguous defaults, a divergent
    # on-disk entry) degrades to a no-op — the harness then raises its own
    # credential error.
    try:
        config = effective_config_with_detected(load_config())
        if default_provider_for_harness(config, brain_harness) is not None:
            return
        on_disk = _load_global_config()
        disk_block = on_disk.get("providers") if isinstance(on_disk, dict) else None
        if not isinstance(disk_block, dict):
            return
        # Skip ambient-detected entries (not on disk) — auto-defaulted upstream.
        candidates = [
            (entry_name, entry)
            for entry_name, entry in load_providers(config).items()
            if family in provider_families(entry) and entry_name in disk_block
        ]
        if not candidates:
            return
        entry_name, entry = candidates[0]
        _save_global_config({"providers": set_default_provider(disk_block, entry_name, family)})
        family_name = family_label(family)
        credential_name = _credential_label(entry_name, entry)
        # Announce: this mutates the user's config on a launch command.
        if len(candidates) > 1:
            message = (
                f"No default {family_name} credential set — "
                f"using {credential_name} "
                f"({len(candidates)} {family_name} credentials found; "
                "pick another with: omnigent /model) and saving it as the default."
            )
        else:
            message = (
                f"No default {family_name} credential set — "
                f"using {credential_name} and saving it as the default "
                "(change anytime with: omnigent /model)."
            )
        click.echo(
            message,
            err=True,
        )
        return
    except (OSError, yaml.YAMLError, OmnigentError):
        return


#: Brain-fallback harness priority for bundled agents — mirrors
#: :func:`_pick_first_run_harness` so the shorthands and bare ``omnigent``
#: agree on which credentialed harness a launch falls back to.
_BUNDLED_BRAIN_FALLBACK_PRIORITY = ("claude-sdk", "codex", "pi")


def _bundled_agent_brain_harness_fallback(name: str) -> str | None:
    """Pick a credentialed fallback harness when the brain's family has none.

    Polly's and Debby's brains pin ``claude-sdk``; a user whose only
    credential serves another family (e.g. a Codex subscription) would
    otherwise launch a brain with no credential at all — the session starts
    and every turn dies with another CLI's login error, even though bare
    ``omnigent`` routes the same config to a working harness. Mirror
    :func:`_pick_first_run_harness`'s priority over the same ambient-merged
    config: when NO credential serves the brain's family, fall back to the
    first harness that resolves a default, announcing the reroute (to
    stderr) so the user knows which credential the brain runs on.

    Deliberately narrow: any credential serving the brain's family keeps
    the declared brain (a non-default one is promoted by
    :func:`_ensure_bundled_agent_brain_credential`), and any config read
    error degrades to a no-op so the launch surfaces its own error.

    :param name: Bundled example directory name, e.g. ``"polly"``.
    :returns: The canonical fallback harness id, e.g. ``"codex"``, or
        ``None`` when the brain should keep its declared harness.
    """
    from omnigent.errors import OmnigentError
    from omnigent.onboarding.configure_models import family_label
    from omnigent.onboarding.detected import effective_config_with_detected
    from omnigent.onboarding.provider_config import (
        default_provider_for_harness,
        first_available_provider,
        harness_family,
        load_config,
    )

    brain_harness = _bundled_agent_brain_harness(name)
    if brain_harness is None:
        return None
    family = harness_family(brain_harness)
    if family is None:
        return None
    try:
        config = effective_config_with_detected(load_config())
        if first_available_provider(config, family) is not None:
            return None
        for candidate in _BUNDLED_BRAIN_FALLBACK_PRIORITY:
            if candidate == brain_harness:
                continue
            provider = default_provider_for_harness(config, candidate)
            if provider is None:
                continue
            credential_name = _credential_label(provider.name, provider)
            click.echo(
                f"No {family_label(family)} credential is configured — "
                f"{name}'s brain runs on {brain_harness} by default. "
                f"Launching on the {candidate} harness instead, using "
                f"{credential_name}. Add a {family_label(family)} credential "
                f"anytime with: {cli_invocation()} setup",
                err=True,
            )
            return candidate
    except (OSError, yaml.YAMLError, OmnigentError):
        return None
    return None


def _forwarded_run_params(run_args: tuple[str, ...]) -> dict[str, Any] | None:
    """Parse pass-through ``run`` args with ``run``'s own Click parser.

    Resilient mode (no callbacks, no prompts, errors swallowed) so flag-shape
    handling — attached short options (``-rID``), option values that merely
    look like flags (``-p --harness``) — agrees exactly with the downstream
    dispatch instead of re-implementing Click's rules by hand.

    :param run_args: Unparsed pass-through CLI args for ``run``.
    :returns: The parsed ``run`` params, or ``None`` for malformed args — the
        forwarded ``run`` re-parses and reports them, so nothing launches or
        mutates on this partial parse.
    """
    try:
        with run.make_context("omnigent run", list(run_args), resilient_parsing=True) as ctx:
            return dict(ctx.params)
    except click.ClickException:
        return None


def _forwarded_run_requests_help(run_args: tuple[str, ...], params: dict[str, Any]) -> bool:
    """Whether forwarded ``run`` args carry a real ``--help``.

    A ``--help`` consumed as an option VALUE (e.g. ``-p --help``) is prompt text,
    not a help request; the parsed *params* resolve which.
    """
    return "--help" in run_args and all(
        value != "--help" for value in params.values() if isinstance(value, str)
    )


def _bundled_brain_fallback_applies(run_args: tuple[str, ...]) -> bool:
    """Whether this bundled launch may reroute its brain harness.

    The credential-driven fallback (:func:`_bundled_agent_brain_harness_fallback`)
    only applies to a fresh, local, unpinned launch: an explicit
    ``--harness`` / ``--model`` is the user's own pick, a
    resume/continue/fork re-enters a conversation whose brain is already
    decided, and a remote ``--server`` (flag or configured default) can
    supply the brain's routing server-side (e.g. a managed gateway), so a
    missing local credential there is not evidence the brain can't run.

    :param run_args: Unparsed pass-through CLI args for ``run``.
    :returns: ``True`` when the fallback may inject ``--harness``.
    """
    params = _forwarded_run_params(run_args)
    if params is None:
        return False
    # A real --help never launches, so keep the fallback (and its notice) out.
    if _forwarded_run_requests_help(run_args, params):
        return False
    if params.get("harness") is not None or params.get("model") is not None:
        return False
    if (
        params.get("resume") is not None
        or params.get("resume_latest")
        or params.get("fork_session_id") is not None
    ):
        return False
    server = params.get("server")
    if server is not None:
        return _is_local_server_request(server)
    configured = _load_effective_config().get("server")
    if isinstance(configured, str) and configured and not _is_local_server_request(configured):
        return False
    return True


def _reject_reserved_devin_resume_args(devin_args: tuple[str, ...]) -> None:
    """Reject Devin-owned resume/session flags in passthrough args.

    Omnigent owns resume: it maps a conversation id to Devin's own session id
    and passes ``--resume <devin_session_id>`` itself, so a user-supplied
    ``--resume``/``-c`` would fight it and reattach the wrong session. Same for
    ``--config``/``--export``, which carry the Omnigent hook wiring.
    """
    reserved = {"--resume", "-r", "--continue", "-c", "--config", "--export"}
    if any(arg == flag or arg.startswith(f"{flag}=") for arg in devin_args for flag in reserved):
        raise click.UsageError(
            "Devin resume/config flags are reserved for Omnigent handling; use "
            "`omnigent devin --resume [CONVERSATION]` instead."
        )


def _reject_reserved_kiro_resume_args(kiro_args: tuple[str, ...]) -> None:
    """Reject Kiro-owned resume flags in passthrough args."""
    reserved = {"--resume", "--resume-id", "--resume-picker"}
    if any(arg == flag or arg.startswith(f"{flag}=") for arg in kiro_args for flag in reserved):
        raise click.UsageError(
            "Kiro resume flags are reserved for Omnigent resume handling; use "
            f"`{cli_invocation()} kiro --resume [CONVERSATION]` instead."
        )


def _reject_reserved_codex_transport_args(codex_args: tuple[str, ...]) -> None:
    """Reject Codex transport args that the runner owns in passthrough args.

    The runner starts Codex's app-server and attaches the TUI itself, so a
    session created with ``app-server``/``--listen``/``--remote`` could only
    fail at terminal start.
    """
    from omnigent.harnesses.codex_native.launch_args import reserved_codex_transport_arg

    reserved = reserved_codex_transport_arg(codex_args)
    if reserved is not None:
        raise click.UsageError(
            f"{reserved!r} is reserved for Omnigent, which starts Codex's app-server "
            f"and attaches the TUI itself. Drop it from `{cli_invocation()} codex`, "
            "or run `codex app-server` directly for a standalone app-server."
        )


def _build_kiro_launch_args(
    *,
    effort: str | None,
    kiro_agent: str | None,
    trust_tools: tuple[str, ...],
    trust_all_tools: bool,
    passthrough_args: tuple[str, ...],
) -> tuple[str, ...]:
    """Build mapped Kiro CLI args for the runner-owned terminal launch."""
    args: list[str] = []
    if effort:
        args.extend(["--effort", effort])
    if kiro_agent:
        args.extend(["--agent", kiro_agent])
    for tool in trust_tools:
        args.extend(["--trust-tools", tool])
    if trust_all_tools:
        args.append("--trust-all-tools")
    args.extend(passthrough_args)
    return tuple(args)


def _run_bundled_agent(name: str, run_args: tuple[str, ...]) -> None:
    """Forward a bundled-agent subcommand to ``run`` on its packaged path.

    Implements ``omnigent polly`` / ``omnigent debby``: resolves the bundled
    example directory and re-dispatches through the ``run`` command's own
    parser, so every ``run`` flag (``--server``, ``-p``, ``--resume``, ...)
    works unchanged on the agent shorthands without duplicating ``run``'s
    option declarations.

    ``prog_name`` is pinned to ``"omnigent run"`` so context-derived output —
    usage errors and the :func:`_build_resume_parts` replay prefix — renders
    as the canonical ``omnigent run <path>`` form, which stays valid when
    replayed.

    :param name: Bundled example directory name, e.g. ``"polly"``.
    :param run_args: Unparsed pass-through CLI args for ``run``,
        e.g. ``("-p", "review the last commit")``.
    """
    # Polly/Debby launch with the first available credential for their
    # brain's family when no specific one is configured up front.
    _ensure_bundled_agent_brain_credential(name)
    # When NO credential serves the brain's family at all (e.g. a Codex-only
    # user launching polly's claude-sdk brain), reroute the brain to the first
    # credentialed harness — mirroring bare ``omnigent``'s first-run pick — so
    # the session doesn't start with a credential-less brain whose every turn
    # dies with another CLI's login error. An explicit --harness/--model or a
    # resume/fork/remote-server launch is left alone (the user's pick, an
    # already-decided conversation, or server-side routing wins).
    extra_args: tuple[str, ...] = ()
    if _bundled_brain_fallback_applies(run_args):
        fallback_harness = _bundled_agent_brain_harness_fallback(name)
        if fallback_harness is not None:
            extra_args = ("--harness", fallback_harness)
    # standalone_mode=False propagates ClickExceptions to main()'s handler
    # (CLI diagnostics logging + setup hint) instead of exiting inline,
    # matching the outer `cli(args=argv, standalone_mode=False)` dispatch.
    run.main(
        args=[_bundled_example_path(name), *extra_args, *run_args],
        prog_name="omnigent run",
        standalone_mode=False,
    )


def _missing_harness_sdk_error(harness: str, gated: _ExtrasGatedHarness) -> click.ClickException:
    """Error for an extras-gated launch whose SDK is not installed.

    Names the SDK, the install command for this install shape and the setup
    route, instead of booting a REPL whose first turn fails on the lazy import.

    :param harness: The shorthand command, e.g. ``"copilot"``.
    :param gated: Its :func:`_extras_gated_harnesses` entry.
    :returns: The exception to raise.
    """
    from omnigent.cli_diagnostics import SUPPRESS_RECOVERY_HINT_ATTR
    from omnigent.onboarding.extra_install import extra_install_display

    prog = cli_invocation()
    exc = click.ClickException(
        f"{gated.label}'s SDK ({gated.sdk}) isn't installed, so `{prog} {harness}` can't "
        f"run on this machine. Install the optional `{gated.extra}` extra:\n\n"
        f"    {extra_install_display(gated.extra)}\n\n"
        f"or run `{prog} setup` and open {gated.label} to install it from there."
    )
    # A missing dependency is not something `omnigent stop` can fix.
    setattr(exc, SUPPRESS_RECOVERY_HINT_ATTR, True)
    return exc


def _run_harness_shorthand(harness: str, run_args: tuple[str, ...]) -> None:
    """Forward a harness shorthand (``omnigent copilot``) to ``run --harness``, the
    way :func:`_run_bundled_agent` forwards ``polly``; an explicit ``--harness`` in
    *run_args* is a usage error rather than a silent override.

    An extras-gated harness (:func:`_extras_gated_harnesses`) imports its SDK lazily
    on the first turn, so a launch without the SDK would boot a REPL whose first
    message can only fail; it stops here and names the install instead. This holds
    with ``--server`` too: the forwarded ``--harness`` makes :func:`_dispatch_run`
    run the harness in this machine's runner, not on the server's hosts."""
    if any(arg == "--harness" or arg.startswith("--harness=") for arg in run_args):
        raise click.UsageError(
            f"`{cli_invocation()} {harness}` always uses the {harness} harness; drop "
            f"--harness, or use `{cli_invocation()} run --harness <name>` to pick another."
        )
    gated = _extras_gated_harnesses().get(harness)
    if gated is not None and not gated.installed():
        params = _forwarded_run_params(run_args)
        if params is not None and not _forwarded_run_requests_help(run_args, params):
            raise _missing_harness_sdk_error(harness, gated)
    run.main(
        args=["--harness", harness, *run_args],
        prog_name="omnigent run",
        standalone_mode=False,
    )


# Native coding-agent (TUI) subcommands (claude/codex/pi/…) live in
# omnigent.cli_native; register them on the group here, at module bottom, so the
# shared launch helpers their bodies close over are already defined.
_register_native_commands(cli)


if __name__ == "__main__":
    cli()

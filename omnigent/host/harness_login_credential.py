"""Materialize the session owner's per-user harness logins on this host.

Called by ``omnigent host`` at startup, beside the GitHub and Databricks
broker wiring (:mod:`omnigent.git_credential_github`,
:mod:`omnigent.host.databricks_credential`). This is generic execution-host
plumbing, not sandbox-specific: it runs on any server-launched host — a
managed sandbox, a shared host, or a remote runner host — identified by the
launch token the server injected (:data:`HOST_TOKEN_ENV_VAR`). A person's
own host has no launch token, so this is a no-op there and local CLI logins
are untouched (the server stores nothing for them).

For each harness the owner connected in Settings, the access token is
fetched from the generic host credential broker
(:mod:`omnigent.server.routes.host_credentials`, ``provider=<cli>``) and
materialized in the form that harness reads:

- **Codex**: ``CODEX_ACCESS_TOKEN`` in the host environment only (forwarded
  to runners by the harness-credential allowlist).
- **Copilot**: ``COPILOT_GITHUB_TOKEN`` in the host environment only —
  never ``GH_TOKEN`` / ``GITHUB_TOKEN``, which unrelated tools would pick
  up as a general GitHub credential.
- **Antigravity**: an access-token-only
  ``~/.gemini/antigravity-cli/antigravity-oauth-token`` (0600). The broker
  never vends a refresh token, so none is written; a background re-vend
  rewrites the file before expiry.
- **Claude Code**: no token at rest. A broker-backed ``apiKeyHelper`` is
  merged into the user ``settings.json``; Claude Code re-runs it per its
  helper TTL and the helper fetches a fresh access token from the broker
  on demand (the same shape as the Databricks gateway helper). The
  file-descriptor variant (``CLAUDE_CODE_OAUTH_TOKEN_FILE_DESCRIPTOR``)
  is not used: nothing in the launch chain holds a pipe open across the
  host → runner → Claude spawn, so there is no fd to hand over.

A harness is materialized only when the host config's family default does
not route that family elsewhere: when the rendered per-owner config locks
a family to the deployment provider (or defaults it to a gateway), the
owner's login for that family is left unmaterialized so it cannot hijack
the locked route. Copilot serves no family and always materializes.

Best-effort throughout: a broker fault, an unconnected harness, or an
unwritable home leaves ambient configuration untouched and never blocks
host startup. A definitive "not connected" (disconnect) removes material
this module previously installed (Claude helper, agy token file) so
vending stops at the next host launch; environment variables are only
ever set, never cleared, because an ambient deployment token is the
operator's fallback, not ours to remove.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import json
import logging
import os
import shlex
import sys
import tempfile
import threading
import time
from collections.abc import Mapping, MutableMapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

import httpx
import yaml

from omnigent.host.identity import HOST_TOKEN_ENV_VAR, MANAGED_HOST_TOKEN_HEADER
from omnigent.telemetry.request_headers import client_identity_headers

_logger = logging.getLogger(__name__)

#: Harness CLIs with per-user logins, in materialization order.
HARNESS_LOGIN_CLIS: tuple[str, ...] = ("codex", "claude", "antigravity", "copilot")

#: Model family each CLI serves; Copilot serves none (never a default).
_CLI_FAMILY: dict[str, str | None] = {
    "codex": "openai",
    "claude": "anthropic",
    "antigravity": "gemini",
    "copilot": None,
}

_TIMEOUT_S = 15.0
_RETRY_BACKOFF_S: tuple[float, ...] = (0.5, 1.0)

# Broker coordinates + materialization state, beside the host config. Holds
# the launch token (already present in this host's environment) and a
# fingerprint of the agy file we wrote — never a harness token.
_SIDECAR_RELATIVE = Path(".omnigent") / "harness-login-broker.json"

# Claude Code re-runs the apiKeyHelper after this TTL; the broker vends a
# ~1h access token, so re-mint well before expiry (mirrors the gateway
# helper cadence in the native Claude harness).
_CLAUDE_HELPER_TTL_MS = 900_000

# Re-vend this long before the earliest materialized token expires.
_REFRESH_MARGIN_S = 300.0
_REFRESH_MIN_S = 60.0
_REFRESH_MAX_S = 1800.0
_REFRESH_INTERVAL_ENV_VAR = "OMNIGENT_HARNESS_LOGIN_REFRESH_INTERVAL_S"


@dataclass
class MaterializationResult:
    """Outcome of one :func:`configure_host_harness_logins` pass.

    :param materialized: CLIs whose login was materialized this pass.
    :param expires_at: Broker-reported expiry (epoch seconds) per CLI,
        for CLIs that report one; drives the re-vend cadence.
    """

    materialized: tuple[str, ...] = ()
    expires_at: dict[str, float] = field(default_factory=dict)


def _credential_url(server: str, host_id: str, cli: str) -> str:
    return f"{server.rstrip('/')}/v1/hosts/{host_id}/credentials/{cli}"


def _fetch(
    server: str, host_id: str, host_token: str, cli: str
) -> tuple[dict[str, Any] | None, bool]:
    """Fetch one broker payload; return ``(payload, definitive)``.

    ``definitive`` is ``True`` when the broker answered conclusively
    (connected, not connected, or provider unknown) and ``False`` on a
    transient fault, so callers can tell "disconnected — remove stale
    material" from "unknown — leave everything as it is". Connection
    errors, 429 and 5xx are retried inside one timeout budget, mirroring
    the Databricks broker fetch.
    """
    deadline = time.monotonic() + _TIMEOUT_S
    for attempt in range(len(_RETRY_BACKOFF_S) + 1):
        if attempt:
            pause = _RETRY_BACKOFF_S[attempt - 1]
            if time.monotonic() + pause >= deadline:
                return None, False
            time.sleep(pause)
        try:
            resp = httpx.get(
                _credential_url(server, host_id, cli),
                headers={**client_identity_headers(), MANAGED_HOST_TOKEN_HEADER: host_token},
                timeout=max(deadline - time.monotonic(), 0.1),
            )
        except httpx.TransportError:
            continue
        except httpx.HTTPError:
            return None, False
        if resp.status_code == 429 or resp.status_code >= 500:
            continue
        if resp.status_code == 404:
            # Provider not configured on this server: definitively nothing
            # to materialize (and nothing of ours should linger).
            return None, True
        if resp.status_code != 200:
            return None, False
        try:
            payload = resp.json()
        except ValueError:
            return None, False
        return (payload if isinstance(payload, dict) else None), True
    return None, False


def _expiry_epoch(value: Any) -> float | None:
    """Normalize an expiry (epoch seconds or ISO-8601 string) to epoch seconds."""
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
        except ValueError:
            return None
    return None


def _atomic_write(path: Path, content: str, *, mode: int = 0o600) -> bool:
    """Write *content* to *path* atomically with *mode*; ``False`` on failure."""
    temporary_path: Path | None = None
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(
            "w", encoding="utf-8", dir=path.parent, prefix=f".{path.name}.", delete=False
        ) as handle:
            temporary_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_path, mode)
        os.replace(temporary_path, path)
    except OSError:
        return False
    finally:
        if temporary_path is not None:
            with contextlib.suppress(OSError):
                temporary_path.unlink()
    return True


def _sidecar_path(home: Path) -> Path:
    return home / _SIDECAR_RELATIVE


def _read_sidecar(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _write_sidecar(path: Path, state: Mapping[str, Any]) -> bool:
    return _atomic_write(path, json.dumps(dict(state), sort_keys=True) + "\n")


def _family_routed_elsewhere(config_path: Path | None, cli: str) -> bool:
    """Whether host config defaults *cli*'s family to a different provider.

    Reads the rendered ``providers:`` block raw (no credential resolution).
    A family default naming a subscription entry for this CLI, or no
    default at all, leaves the owner's login free to materialize; a
    default naming anything else (gateway, another CLI, a locked
    deployment provider) means the operator routed the family away from
    this login. Unreadable config is treated as "no routing opinion" —
    the broker connection is the owner's intent.
    """
    family = _CLI_FAMILY.get(cli)
    if family is None or config_path is None:
        return False
    try:
        config = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return False
    providers = config.get("providers") if isinstance(config, dict) else None
    if not isinstance(providers, dict):
        return False
    for entry in providers.values():
        if not isinstance(entry, dict):
            continue
        default = entry.get("default")
        families = (
            [default]
            if isinstance(default, str)
            else list(default)
            if isinstance(default, list)
            else []
        )
        # ``default: true`` claims every family the entry serves; for a
        # subscription that is its CLI's family, for a family-block entry
        # the families it declares.
        if default is True:
            if entry.get("kind") == "subscription":
                families = [_CLI_FAMILY.get(str(entry.get("cli"))) or ""]
            else:
                families = [name for name in ("anthropic", "openai", "gemini") if name in entry]
        if family not in families:
            continue
        return not (entry.get("kind") == "subscription" and entry.get("cli") == cli)
    return False


def _claude_settings_path(home: Path, environ: Mapping[str, str]) -> Path:
    configured = environ.get("CLAUDE_CONFIG_DIR")
    return (Path(configured) if configured else home / ".claude") / "settings.json"


def _claude_helper_command(sidecar: Path) -> str:
    module = "omnigent.host.harness_login_credential"
    return f"python3 -m {module} token claude --coords {shlex.quote(str(sidecar))}"


def _install_claude_helper(home: Path, environ: Mapping[str, str], sidecar: Path) -> bool:
    """Merge the broker apiKeyHelper into Claude's user settings.

    An existing helper that is not ours is the operator's/user's own
    gateway wiring and is never clobbered — materialization is skipped.
    """
    path = _claude_settings_path(home, environ)
    settings: dict[str, Any] = {}
    if path.exists():
        try:
            loaded = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return False
        if not isinstance(loaded, dict):
            return False
        settings = loaded
    helper = _claude_helper_command(sidecar)
    existing = settings.get("apiKeyHelper")
    if existing not in (None, "", helper):
        _logger.info("Harness logins: Claude settings already name an apiKeyHelper; skipping")
        return False
    settings["apiKeyHelper"] = helper
    env_block = settings.get("env")
    env_block = dict(env_block) if isinstance(env_block, dict) else {}
    env_block.setdefault("CLAUDE_CODE_API_KEY_HELPER_TTL_MS", str(_CLAUDE_HELPER_TTL_MS))
    settings["env"] = env_block
    return _atomic_write(path, json.dumps(settings, indent=2) + "\n")


def _remove_claude_helper(home: Path, environ: Mapping[str, str], sidecar: Path) -> None:
    """Remove our apiKeyHelper (only ours) after a definitive disconnect."""
    path = _claude_settings_path(home, environ)
    try:
        settings = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return
    if not isinstance(settings, dict) or settings.get("apiKeyHelper") != _claude_helper_command(
        sidecar
    ):
        return
    del settings["apiKeyHelper"]
    _atomic_write(path, json.dumps(settings, indent=2) + "\n")


def _agy_token_path(home: Path) -> Path:
    return home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"


def _install_agy_token(home: Path, token: str, expires_at: float | None) -> str | None:
    """Write the access-only agy token file (0600); return its fingerprint."""
    payload: dict[str, Any] = {"access_token": token, "token_type": "Bearer"}
    if expires_at is not None:
        payload["expiry"] = datetime.fromtimestamp(expires_at).astimezone().isoformat()
    content = json.dumps({"auth_method": "oauth", "token": payload}) + "\n"
    if not _atomic_write(_agy_token_path(home), content):
        return None
    return hashlib.sha256(content.encode()).hexdigest()


def _remove_agy_token(home: Path, fingerprint: Any) -> None:
    """Remove the agy token file only if it is still the one we wrote."""
    if not isinstance(fingerprint, str) or not fingerprint:
        return
    path = _agy_token_path(home)
    try:
        content = path.read_bytes()
    except OSError:
        return
    if hashlib.sha256(content).hexdigest() == fingerprint:
        with contextlib.suppress(OSError):
            path.unlink()


def configure_host_harness_logins(
    server_url: str,
    host_id: str,
    *,
    home: Path | None = None,
    environ: MutableMapping[str, str] | None = None,
    config_path: Path | None = None,
) -> MaterializationResult:
    """Materialize the owner's connected harness logins on this host.

    No-op (empty result) without a launch token — a person's own host,
    where local logins stay exactly as they are. Best-effort per harness:
    one harness failing never blocks the others or host startup.

    :param server_url: Omnigent server the broker lives on.
    :param host_id: This host's server-chosen id.
    :param home: Home directory to materialize into; defaults to ``$HOME``.
    :param environ: Environment to set runner-facing vars in; defaults to
        ``os.environ`` (runners inherit the allowlisted subset at spawn).
    :param config_path: Rendered host ``config.yaml`` consulted for family
        routing/locks; ``None`` skips the routing check.
    :returns: Which CLIs materialized and their broker-reported expiries.
    """
    env: MutableMapping[str, str] = os.environ if environ is None else environ
    host_token = env.get(HOST_TOKEN_ENV_VAR) or ""
    if not host_token:
        return MaterializationResult()
    resolved_home = home if home is not None else Path.home()
    sidecar = _sidecar_path(resolved_home)
    state = _read_sidecar(sidecar)
    materialized: list[str] = []
    expiries: dict[str, float] = {}

    for cli in HARNESS_LOGIN_CLIS:
        if _family_routed_elsewhere(config_path, cli):
            _logger.info("Harness logins: %s family routed elsewhere; not materializing", cli)
            continue
        payload, definitive = _fetch(server_url, host_id, host_token, cli)
        token = payload.get("token") if payload else None
        connected = bool(payload and payload.get("connected") and isinstance(token, str) and token)
        if not connected:
            if definitive:
                # Disconnected (or provider gone): remove only what we
                # installed, so vending truly stops on this host.
                if cli == "claude":
                    _remove_claude_helper(resolved_home, env, sidecar)
                elif cli == "antigravity":
                    _remove_agy_token(resolved_home, state.get("antigravity_fingerprint"))
                    state.pop("antigravity_fingerprint", None)
            continue
        assert isinstance(token, str)
        expires_at = _expiry_epoch(payload.get("expires_at")) if payload else None
        installed = False
        if cli == "codex":
            env["CODEX_ACCESS_TOKEN"] = token
            installed = True
        elif cli == "copilot":
            # COPILOT_GITHUB_TOKEN only — never GH_TOKEN/GITHUB_TOKEN.
            env["COPILOT_GITHUB_TOKEN"] = token
            installed = True
        elif cli == "antigravity":
            fingerprint = _install_agy_token(resolved_home, token, expires_at)
            if fingerprint is not None:
                state["antigravity_fingerprint"] = fingerprint
                installed = True
        elif cli == "claude":
            # Confirm-and-discard: the token proves the connection; the
            # helper re-fetches on demand, so nothing is stored at rest.
            installed = _install_claude_helper(resolved_home, env, sidecar)
        if installed:
            materialized.append(cli)
            if expires_at is not None:
                expiries[cli] = expires_at
            _logger.info("Harness logins: materialized owner's %s login", cli)

    if materialized or state.get("antigravity_fingerprint"):
        state.update({"server": server_url, "host_id": host_id, "host_token": host_token})
        if not _write_sidecar(sidecar, state):
            _logger.info("Harness logins: could not write broker sidecar")
    return MaterializationResult(materialized=tuple(materialized), expires_at=expiries)


def refresh_delay_s(result: MaterializationResult, *, now: float | None = None) -> float:
    """Seconds until the next re-vend: earliest expiry minus margin, clamped."""
    if not result.expires_at:
        return _REFRESH_MAX_S
    earliest = min(result.expires_at.values())
    delay = earliest - (time.time() if now is None else now) - _REFRESH_MARGIN_S
    return min(max(delay, _REFRESH_MIN_S), _REFRESH_MAX_S)


def start_host_harness_login_refresh(
    server_url: str,
    host_id: str,
    *,
    home: Path | None = None,
    config_path: Path | None = None,
    initial: MaterializationResult | None = None,
) -> threading.Thread | None:
    """Keep materialized logins fresh over a long-lived host.

    Claude re-vends itself through the apiKeyHelper; this thread covers
    the static forms — the agy token file is rewritten before expiry and
    the Codex/Copilot env vars are refreshed in the host environment so
    runners spawned later inherit a current token (already-running
    harnesses keep the token they started with). No-op without a launch
    token or when the interval override is non-positive.

    :returns: The started daemon thread, or ``None`` when disabled.
    """
    if not os.environ.get(HOST_TOKEN_ENV_VAR):
        return None
    raw_interval = (os.environ.get(_REFRESH_INTERVAL_ENV_VAR) or "").strip()
    fixed_interval: float | None = None
    if raw_interval:
        try:
            fixed_interval = float(raw_interval)
        except ValueError:
            fixed_interval = None
        if fixed_interval is not None and fixed_interval <= 0:
            return None

    def _loop() -> None:
        result = initial or MaterializationResult()
        while True:
            time.sleep(fixed_interval if fixed_interval is not None else refresh_delay_s(result))
            with contextlib.suppress(Exception):
                result = configure_host_harness_logins(
                    server_url, host_id, home=home, config_path=config_path
                )

    thread = threading.Thread(target=_loop, name="harness-login-refresh", daemon=True)
    thread.start()
    return thread


def main(argv: list[str] | None = None) -> int:
    """Print the owner's current access token for one harness, via the broker.

    Invoked as ``python3 -m omnigent.host.harness_login_credential token
    claude --coords <sidecar>`` by Claude Code's ``apiKeyHelper``. Prints
    nothing (auth fails cleanly) when the sidecar is absent or the broker
    declines — e.g. after disconnect.
    """
    parser = argparse.ArgumentParser(add_help=False)
    parser.add_argument("operation", nargs="?", default="token")
    parser.add_argument("cli", nargs="?", default="claude")
    parser.add_argument("--coords")
    args, _ = parser.parse_known_args(argv)
    if args.operation != "token" or args.cli not in HARNESS_LOGIN_CLIS:
        return 0
    sidecar = Path(args.coords) if args.coords else _sidecar_path(Path.home())
    state = _read_sidecar(sidecar)
    server, host_id, host_token = (
        state.get("server"),
        state.get("host_id"),
        state.get("host_token"),
    )
    if not all(isinstance(value, str) and value for value in (server, host_id, host_token)):
        return 0
    payload, _definitive = _fetch(str(server), str(host_id), str(host_token), args.cli)
    token = payload.get("token") if payload else None
    if not payload or not payload.get("connected") or not isinstance(token, str) or not token:
        return 0
    sys.stdout.write(token + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

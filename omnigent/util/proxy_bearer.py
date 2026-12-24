"""Front-door bearer for sandbox hosts behind an authenticating reverse proxy.

In legacy mode the launcher writes the owner's short-lived bearer into a private sandbox file
(named by ``OMNIGENT_PROXY_BEARER_FILE``) and refreshes it on start, resume, and
keepalive, so the host and its runners get past the proxy (e.g. Databricks Apps).
"""

from __future__ import annotations

import configparser
import os
from pathlib import Path
from urllib.parse import urlsplit

PROXY_BEARER_FILE_ENV_VAR = "OMNIGENT_PROXY_BEARER_FILE"
SANDBOX_WORKSPACE_ENV_VAR = "OMNIGENT_PROXY_BEARER_WORKSPACE"
#: The only server the bearer may be sent to, set next to the file by the launcher.
PROXY_BEARER_SERVER_URL_ENV_VAR = "OMNIGENT_PROXY_BEARER_SERVER_URL"


def proxy_bearer_configured() -> bool:
    """Whether the launcher selected a front-door credential source."""
    return any(
        os.environ.get(key, "").strip()
        for key in (PROXY_BEARER_FILE_ENV_VAR, SANDBOX_WORKSPACE_ENV_VAR)
    )


def _sandbox_bearer(workspace: str) -> str | None:
    """Re-read the platform's rotating DEFAULT profile without SDK environment fallback."""
    from omnigent.runtime.credentials.databricks import _try_resolve_from_cfg

    config = os.environ.get("DATABRICKS_CONFIG_FILE", "")
    if not Path(config).is_absolute():
        return None
    try:
        credentials = _try_resolve_from_cfg(None, Path(config))
    except (OSError, UnicodeError, configparser.Error):
        return None
    if credentials is None or credentials.host.lower() != workspace.lower():
        return None
    return credentials.token if not any(char.isspace() for char in credentials.token) else None


def _normalize_url(url: str) -> str:
    parts = urlsplit(url.strip())
    return f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path.rstrip('/')}"


def proxy_bearer_allowed_for(server_url: str) -> bool:
    """Whether the bearer may be sent to *server_url* (the launcher-configured server)."""
    allowed = os.environ.get(PROXY_BEARER_SERVER_URL_ENV_VAR, "").strip()
    return bool(allowed) and _normalize_url(allowed) == _normalize_url(server_url)


def read_proxy_bearer(server_url: str | None = None) -> str | None:
    """Return the current proxy bearer, or ``None`` when unset or unreadable.

    :param server_url: The server the caller is about to call, e.g.
        ``"https://omnigent.example.com"``. When given, the bearer is returned
        only if it matches the launcher-configured server, so the owner's token
        is never sent anywhere else. ``None`` is for the host's own server calls.
    """
    path = os.environ.get(PROXY_BEARER_FILE_ENV_VAR, "").strip()
    workspace = os.environ.get(SANDBOX_WORKSPACE_ENV_VAR, "").strip()
    if workspace:
        if (
            path
            or not server_url
            or server_url.rstrip("/")
            != os.environ.get(PROXY_BEARER_SERVER_URL_ENV_VAR, "").rstrip("/")
        ):
            return None
        try:
            parts = urlsplit(server_url)
        except ValueError:
            return None
        if (
            parts.scheme != "https"
            or not parts.hostname
            or parts.username is not None
            or parts.query
            or parts.fragment
        ):
            return None
        return _sandbox_bearer(workspace)
    if not path:
        return None
    if server_url is not None and not proxy_bearer_allowed_for(server_url):
        return None
    try:
        token = Path(path).read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None
    return token or None

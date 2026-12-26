"""Host identity management for ``omnigent host``.

Reads or creates the ``host`` section in the user-level ``config.yaml``.
The host identity is auto-generated on first ``omnigent host``
if the section does not exist.
"""

from __future__ import annotations

import contextlib
import ipaddress
import os
import re
import socket
import tempfile
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from omnigent.config import global_config_path
from omnigent.host import identity_env
from omnigent.util.uuid import InvalidUuidError, uuid_to_bytes

CONFIG_PATH = Path.home() / ".omnigent" / "config.yaml"

# The HOST_ID / HOST_NAME / HOST_TOKEN env-var names live in the dependency-free
# leaf module omnigent.host.identity_env so the warm-pool readiness probe can
# read them without importing this module's YAML/config dependencies. Bind them
# here too so existing ``omnigent.host.identity`` callers keep working.
HOST_ID_ENV_VAR = identity_env.HOST_ID_ENV_VAR
HOST_NAME_ENV_VAR = identity_env.HOST_NAME_ENV_VAR
HOST_TOKEN_ENV_VAR = identity_env.HOST_TOKEN_ENV_VAR

# WebSocket upgrade header carrying a managed host's launch token.
# Mirrors the runner tunnel's X-Omnigent-Runner-Tunnel-Token pattern:
# a dedicated header (not Authorization) so the credential can't be
# confused with a user Bearer token by intermediate proxies or the
# auth provider.
MANAGED_HOST_TOKEN_HEADER = "X-Omnigent-Host-Token"

# The hostname a generated ``host.name`` was taken from. ``None`` marks an
# explicitly chosen name, which never follows hostname changes.
NAME_FROM_HOSTNAME_KEY = "name_from_hostname"

# Configs written before NAME_FROM_HOSTNAME_KEY: an EC2 private-IP hostname such
# as "ip-10-90-45-193" is taken to be generated, so a re-provisioned box can rename.
_EC2_HOSTNAME_PATTERN = re.compile(r"ip((?:-[0-9]{1,3}){4})(?:\..+)?")
_PRIVATE_IPV4_NETWORKS = tuple(
    ipaddress.IPv4Network(network) for network in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16")
)


@dataclass
class HostIdentity:
    """Identity of a host machine.

    :param host_id: Stable identifier, e.g.
        ``"a1b2c3d4e5f67890abcdef1234567890"``.
        Format: bare 32-char uuid4 hex.
    :param name: Human-readable name displayed in the Web UI
        host picker, e.g. ``"corey-laptop"``.
    :param refreshed_name: The machine's current hostname when ``name`` was
        generated from an earlier one, e.g. ``"ip-10-90-37-46"``. The host asks
        the server to rename it and saves the name only once the server accepts.
    """

    host_id: str
    name: str
    refreshed_name: str | None = None


HOST_SLICE_KEY_ENABLED_ENV_VAR = "OMNIGENT_HOST_SLICE_KEY_ENABLED"


def export_configured_slice_key(path: Path) -> None:
    """Export ``host.slice_key_enabled`` from *path* as the slice-key env var.

    A managed launch writes the setting into the sandbox's config; exporting it
    once at host startup lets the request-header builder and the host's runners
    (which inherit the env var) all agree. An env var already set wins.

    :param path: The host's ``config.yaml``.
    """
    if os.environ.get(HOST_SLICE_KEY_ENABLED_ENV_VAR) is not None or not path.exists():
        return
    try:
        with open(path) as f:
            cfg = yaml.safe_load(f) or {}
    except yaml.YAMLError:
        # Malformed config is reported by the identity load, not here.
        return
    host_section = cfg.get("host") if isinstance(cfg, dict) else None
    enabled = host_section.get("slice_key_enabled") if isinstance(host_section, dict) else None
    if isinstance(enabled, bool):
        os.environ[HOST_SLICE_KEY_ENABLED_ENV_VAR] = "1" if enabled else "0"


def host_config_path(path: Path | None = None) -> Path:
    """Return the effective config path used for host identity."""
    return path if path is not None else global_config_path(CONFIG_PATH)


def _read_config(path: Path) -> dict[str, object]:
    """Return the parsed config at *path*, or an empty dict when it is absent."""
    if not path.exists():
        return {}
    with open(path) as f:
        return yaml.safe_load(f) or {}


def _write_config(path: Path, cfg: dict[str, object]) -> None:
    """Atomically replace the config at *path* (the file a symlink points to)."""
    path = Path(os.path.realpath(path))
    path.parent.mkdir(parents=True, exist_ok=True)
    # Rename a sibling temp file over the target so a crash can't truncate the
    # config. Keep mkstemp's 0600 mode for this per-user identity file; don't widen it.
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as f:
            yaml.safe_dump(cfg, f, default_flow_style=False, sort_keys=True)
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def _host_section(cfg: dict[str, object]) -> dict[str, Any]:
    """Return the config's ``host`` section, or a new empty one."""
    host_section = cfg.get("host")
    return host_section if isinstance(host_section, dict) else {}


def _is_generated_name(host_section: dict[str, Any], name: str) -> bool:
    """Whether *name* was generated from a hostname rather than chosen."""
    if NAME_FROM_HOSTNAME_KEY in host_section:
        return host_section[NAME_FROM_HOSTNAME_KEY] == name
    match = _EC2_HOSTNAME_PATTERN.fullmatch(name) if isinstance(name, str) else None
    if match is None:
        return False
    try:
        address = ipaddress.IPv4Address(match.group(1)[1:].replace("-", "."))
    except ipaddress.AddressValueError:
        return False
    return any(address in network for network in _PRIVATE_IPV4_NETWORKS)


def _refreshed_name(host_section: dict[str, Any], name: str) -> str | None:
    """Return the current hostname when *name* was generated from an earlier one."""
    if not _is_generated_name(host_section, name):
        return None
    hostname = socket.gethostname()
    return hostname if hostname and hostname != name else None


def _validated_host_id(host_id: str, *, source: str, remedy: str) -> str:
    """Normalize *host_id* and verify it is a valid (UUID-shaped) host id.

    Host ids are stored server-side in a UUID column, so the tunnel route
    normalises the ``{host_id}`` path segment through
    :func:`omnigent.db.db_models.uuid_to_bytes` and refuses anything that
    is not a 32-char hex uuid (optionally dashed or legacy-prefixed). A
    refusal there happens *before* the WebSocket is accepted, so it reaches
    the client as an opaque ``HTTP 403`` with no body — indistinguishable
    from an auth failure. Validating the id here, where it enters the
    process from the env override or config file, turns that confusing
    remote rejection into a loud, local, actionable error.

    Reuses the database column's canonical normalizer without importing the
    server's ORM models into the host process.

    :param host_id: The raw host id from the env override or config file.
    :param source: Where it came from, named in the error (e.g. the env var).
    :param remedy: How to fix it, appended to the error message.
    :returns: The normalized (to bare hex, legacy-prefix-stripped) host id.
    :raises ValueError: If *host_id* is not a valid uuid-shaped host id.
    """
    try:
        # Validate and normalize to bare hex (16 bytes -> 32-char hex string)
        normalized = uuid_to_bytes(host_id).hex()
    except InvalidUuidError:
        raise ValueError(
            f"{source} is not a valid host id: {host_id!r}. Host ids must be "
            'UUIDs (generate one with `python -c "import uuid; '
            'print(uuid.uuid4().hex)"`). ' + remedy
        ) from None
    return normalized


def load_or_create_host_identity(
    path: Path | None = None,
) -> HostIdentity:
    """Load host identity from config.yaml, or create it if absent.

    Reads the ``host:`` section from the config file. If the
    section does not exist, generates a fresh ``host_id``, sets
    ``name`` to the machine's hostname, writes the section back,
    and returns the identity.

    A *partial* host section is completed rather than discarded: a
    config.yaml that names the host (``host: {name: my-box}``) but
    omits ``host_id`` keeps that name and only the missing
    ``host_id`` is generated — the user-provided name is never
    clobbered by the machine hostname.

    Environment override: when :data:`HOST_ID_ENV_VAR` and
    :data:`HOST_NAME_ENV_VAR` are both set (a server-managed sandbox
    host), that identity is returned directly without reading or
    writing the config file — managed sandboxes are disposable and the
    server owns their identity. Setting only one of the two is a
    launcher bug and fails loud.

    :param path: Optional config YAML path. Defaults to the user-level path,
        honoring ``OMNIGENT_CONFIG_HOME`` when set.
    :returns: The loaded or newly created :class:`HostIdentity`.
    :raises ValueError: If exactly one of the identity env vars is set.
    """
    path = host_config_path(path)
    env_host_id = os.environ.get(HOST_ID_ENV_VAR)
    env_name = os.environ.get(HOST_NAME_ENV_VAR)
    if (env_host_id is None) != (env_name is None):
        raise ValueError(
            f"{HOST_ID_ENV_VAR} and {HOST_NAME_ENV_VAR} must be set together "
            "(managed-host launch sets both)"
        )
    if env_host_id is not None and env_name is not None:
        return HostIdentity(
            host_id=_validated_host_id(
                env_host_id,
                source=f"${HOST_ID_ENV_VAR}",
                remedy=f"Set {HOST_ID_ENV_VAR} to a UUID, or unset {HOST_ID_ENV_VAR} "
                f"and {HOST_NAME_ENV_VAR} to have one generated automatically.",
            ),
            name=env_name,
        )

    cfg = _read_config(path)
    host_section = _host_section(cfg)
    host_id = host_section.get("host_id")
    name = host_section.get("name")

    # A host_id read from config.yaml must be a valid (UUID-shaped) id, same
    # as the env override — an invalid one would only fail later, remotely, as
    # an opaque tunnel 403.
    config_host_id_remedy = (
        f"Fix host_id in the `host:` block of {path} to a UUID, or remove it "
        "to have one generated automatically."
    )

    # Fully specified: honor the config as-is, nothing to persist.
    if host_id and name:
        return HostIdentity(
            host_id=_validated_host_id(
                host_id, source=f"host_id in {path}", remedy=config_host_id_remedy
            ),
            name=name,
            refreshed_name=_refreshed_name(host_section, name),
        )

    # Otherwise complete the section, preserving any provided value and
    # generating only what's missing, then persist so the identity is
    # stable across calls.
    host_id = (
        _validated_host_id(host_id, source=f"host_id in {path}", remedy=config_host_id_remedy)
        if host_id
        else uuid.uuid4().hex
    )
    if not name:
        name = socket.gethostname()
        host_section[NAME_FROM_HOSTNAME_KEY] = name
    identity = HostIdentity(host_id=host_id, name=name)

    host_section["host_id"] = identity.host_id
    host_section["name"] = identity.name
    cfg["host"] = host_section
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        yaml.safe_dump(cfg, f, default_flow_style=False, sort_keys=True)

    return identity


def reset_host_id(path: Path | None = None) -> tuple[str | None, str]:
    """Replace this machine's persisted ``host_id`` with a fresh one.

    The recovery path for a host registration owned by another identity:
    the server keys hosts by ``host_id``, so once that id is claimed by a
    different account (e.g. a service principal), re-registering under the
    signed-in user is refused with HTTP 409. Minting a fresh id lets the
    machine register as a brand-new host under the current identity.

    The host ``name`` (and every other config key) is preserved; only
    ``host_id`` changes. A missing config or host section is created, same
    as :func:`load_or_create_host_identity`.

    :param path: Optional config YAML path. Defaults to the user-level path,
        honoring ``OMNIGENT_CONFIG_HOME`` when set.
    :returns: ``(old_host_id, new_host_id)`` — ``old_host_id`` is ``None``
        when no identity was persisted before.
    """
    path = host_config_path(path)
    cfg = _read_config(path)
    host_section = _host_section(cfg)

    old_host_id = host_section.get("host_id")
    new_host_id = uuid.uuid4().hex
    host_section["host_id"] = new_host_id
    if "name" not in host_section:
        host_section["name"] = host_section[NAME_FROM_HOSTNAME_KEY] = socket.gethostname()
    cfg["host"] = host_section
    # reset-id is a recovery command run when things are already broken, so a
    # crash mid-write must not truncate the whole config.
    _write_config(path, cfg)

    return (old_host_id if isinstance(old_host_id, str) else None), new_host_id


def record_registered_host_name(name: str, *, loaded_name: str, path: Path | None = None) -> bool:
    """Save the hostname-derived *name* the server registered this host under.

    The write is skipped unless ``host.name`` still holds *loaded_name*, the
    name this host process loaded, as a generated name. A rename or an explicit
    name set meanwhile is kept.

    :param name: The registered name, e.g. ``"ip-10-90-37-46"``.
    :param loaded_name: The name the running host loaded, e.g. ``"ip-10-90-45-193"``.
    :param path: Optional config YAML path. Defaults to the user-level path,
        honoring ``OMNIGENT_CONFIG_HOME`` when set.
    :returns: Whether the config was updated.
    """
    path = host_config_path(path)
    cfg = _read_config(path)
    host_section = _host_section(cfg)
    unchanged = host_section.get("name") == loaded_name
    if not unchanged or not _is_generated_name(host_section, loaded_name):
        return False
    host_section["name"] = host_section[NAME_FROM_HOSTNAME_KEY] = name
    cfg["host"] = host_section
    _write_config(path, cfg)
    return True


def host_identity_env_override_active() -> bool:
    """Whether either identity env var (``OMNIGENT_HOST_ID`` / ``_NAME``) is set.

    These pin the host identity from the environment:
    :func:`load_or_create_host_identity` returns the env identity *without
    reading config.yaml* when both are set, and raises when exactly one is
    set (they must be set together). Either way a :func:`reset_host_id`
    write to the file does not fix the machine's identity, so callers refuse
    the reset and tell the user to unset the env vars.

    Uses ``is not None`` (not truthiness) to match the loader, which treats a
    present-but-empty var as set.

    :returns: ``True`` when at least one of the identity env vars is set.
    """
    return (
        os.environ.get(HOST_ID_ENV_VAR) is not None
        or os.environ.get(HOST_NAME_ENV_VAR) is not None
    )


def load_host_identity_if_present(
    path: Path | None = None,
) -> HostIdentity | None:
    """Return the host identity if one already exists, else ``None`` — no create.

    The read-only sibling of :func:`load_or_create_host_identity`: same
    env-override and config-file lookup, but it NEVER generates or persists an
    identity. Use this from code paths that only want to *read* whether this
    machine is a host (e.g. keying a request by the CLI's own host_id as a
    slice-key fallback), so a bare read can't mint a host identity on a machine
    that is not one, and has no filesystem side effect.

    This read is TOLERANT: an invalid ``host_id`` (a malformed env override or a
    hand-edited ``config.yaml``) — or exactly one identity env var set — yields
    ``None`` rather than raising. This path is the passive slice-key fallback
    that every request's header builder funnels through
    (:func:`omnigent.cli_auth.databricks_request_headers`), so a bad id must
    mean only "don't emit a slice key," never crash unrelated commands (login,
    chat, session list). The loud, actionable fail-fast lives on the
    ``omnigent host`` launch path (:func:`load_or_create_host_identity`), where
    a bad id is the thing the operator is trying to use.

    :param path: Optional config YAML path. Defaults to the user-level path,
        honoring ``OMNIGENT_CONFIG_HOME`` when set.
    :returns: The existing :class:`HostIdentity`, or ``None`` when no usable
        identity is present (absent, half-specified, or invalid).
    """
    path = host_config_path(path)
    env_host_id = os.environ.get(HOST_ID_ENV_VAR)
    env_name = os.environ.get(HOST_NAME_ENV_VAR)
    if (env_host_id is None) != (env_name is None):
        # Half-set override is a launcher bug; surface it on the launch path,
        # not here — a passive header build has no identity to key on.
        return None
    if env_host_id is not None and env_name is not None:
        try:
            host_id = _validated_host_id(
                env_host_id,
                source=f"${HOST_ID_ENV_VAR}",
                remedy="",
            )
        except ValueError:
            return None
        return HostIdentity(host_id=host_id, name=env_name)

    if not path.exists():
        return None
    with open(path) as f:
        cfg = yaml.safe_load(f) or {}
    host_section = cfg.get("host")
    if isinstance(host_section, dict) and "host_id" in host_section and "name" in host_section:
        try:
            host_id = _validated_host_id(
                host_section["host_id"], source=f"host_id in {path}", remedy=""
            )
        except ValueError:
            return None
        return HostIdentity(host_id=host_id, name=host_section["name"])
    return None

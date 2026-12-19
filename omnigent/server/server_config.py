"""Server-side YAML config for the non-CLI entrypoints.

The ``omnigent server`` CLI already takes ``-c/--config`` and reads a
YAML file (see ``omnigent/cli.py``). The hosted entrypoints —
``deploy/docker/entrypoint.py`` and ``deploy/databricks/src/app.py`` —
don't go through that CLI; they build the app directly from env vars.
This module gives those entrypoints the *same* config-file experience a
laptop gets from ``-c``, so a deployment can keep most of its settings
(admins, allowed domains, policy modules, artifact location, host/port,
database URI) in one file on the persistent volume instead of a pile of
env vars.

**Secrets stay in the environment, not this file.** ``DATABASE_URL``,
the session cookie secret, and the OIDC client secret are injected by
compose / ``bootstrap.sh`` / the platform — keeping them out of a
mounted YAML is deliberate (12-factor; the file is operator-editable
and often world-readable on the box). This config holds non-secret
*settings* only.

Resolution order for the config path:

1. ``OMNIGENT_CONFIG`` env var, if set (explicit path).
2. ``<data_dir>/config.yaml`` if it exists — ``<data_dir>`` is the same
   directory the admin list / credentials use (``/data`` in the Docker
   stack, ``~/.omnigent`` on a laptop; see
   :func:`omnigent.server.admin_list.resolve_data_dir`).
3. Otherwise ``None`` — no file, pure env config (back-compat: existing
   env-only deploys keep working unchanged).
"""

from __future__ import annotations

import contextlib
import copy
import logging
import os
import threading
import time
import warnings
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path, PurePath
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, cast

import yaml

from omnigent.server.admin_list import resolve_data_dir

if TYPE_CHECKING:
    from omnigent.inner.native_attachments import FilesystemAttachmentPolicy

logger = logging.getLogger(__name__)

SESSION_TITLE_INSTRUCTIONS_KEY = "session_title_instructions"
#: Agent names the New Chat picker should offer, e.g. ``["polly"]``. Empty or
#: absent offers the full roster.
RESTRICT_TO_AGENT_NAMES_KEY = "restrict_to_agent_names"
#: Agent name a fresh New Chat starts on, e.g. ``"polly"``.
DEFAULT_AGENT_NAME_KEY = "default_agent_name"
#: Canonical harness ids permitted for session creation. Absent/``None`` is
#: unrestricted; an empty list fails closed and permits no harnesses.
ALLOWED_HARNESSES_KEY = "allowed_harnesses"
SESSION_TITLE_INSTRUCTIONS_MAX_CHARS = 4_000


def resolve_config_path() -> Path | None:
    """Resolve the server config file path, or ``None`` if there is none.

    :returns: ``OMNIGENT_CONFIG`` if set; else ``<data_dir>/config.yaml``
        when that file exists; else ``None``.
    """
    explicit = os.environ.get("OMNIGENT_CONFIG", "").strip()
    if explicit:
        return Path(explicit)
    default = resolve_data_dir() / "config.yaml"
    return default if default.is_file() else None


#: The last config file parsed: ``(identity, mapping)``, where the identity is
#: the file's path, inode, size, and modification and change times.
_cached_config: tuple[tuple[str, int, int, int, int], dict[str, Any]] | None = None
_cached_config_lock = threading.Lock()
#: File timestamps are coarse, so two quick same-size rewrites can share an
#: identity. A file changed more recently than this is re-read on every call.
_CONFIG_SETTLE_NS = 1_000_000_000


def load_server_config() -> dict[str, Any]:
    """Load the resolved server config file into a dict.

    Request handlers call this on the event loop, so the parsed file is
    cached: while the file is unchanged, a call costs one ``stat`` instead
    of a read and a YAML parse. An edit to the file applies on the next
    call. Each call returns its own deep copy, which the caller may mutate.

    :returns: The parsed mapping, or an empty dict when no config file is
        resolved. A present-but-unreadable / malformed file logs a
        warning and returns ``{}`` rather than crashing startup — the
        entrypoint then falls back to env + defaults.
    """
    global _cached_config
    path = resolve_config_path()
    if path is None:
        return {}
    try:
        # Read the clock before the stat: a slow parse must not make a snapshot
        # that was unsettled when it was taken look settled.
        checked_at_ns = time.time_ns()
        stat = os.stat(path)
        identity = (str(path), stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns)
        with _cached_config_lock:
            cached = _cached_config
        if cached is not None and cached[0] == identity:
            return copy.deepcopy(cached[1])
        with open(path, encoding="utf-8") as handle:
            data = yaml.safe_load(handle)
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("server config %s unreadable/invalid: %s — falling back to env", path, exc)
        return {}
    if not isinstance(data, dict):
        logger.warning("server config %s is not a mapping — ignoring", path)
        return {}
    logger.info("loaded server config from %s", path)
    if checked_at_ns - max(stat.st_mtime_ns, stat.st_ctime_ns) < _CONFIG_SETTLE_NS:
        return data
    with _cached_config_lock:
        _cached_config = (identity, data)
    return copy.deepcopy(data)


def config_str_list(value: Any) -> list[str]:
    """Coerce a config value into a list of non-empty strings.

    Accepts a YAML list (``["a", "b"]``) or a single scalar (``"a"``);
    anything else yields an empty list. Used for ``admins`` /
    ``allowed_domains`` so a one-entry value doesn't have to be a list.

    :param value: The raw config value, e.g. ``["alice@example.com"]``.
    :returns: A list of stripped, non-empty strings.
    """
    if value is None:
        return []
    items = value if isinstance(value, list) else [value]
    return [str(item).strip() for item in items if str(item).strip()]


def automation_trigger_poll_minutes(config: Mapping[str, Any]) -> int:
    """Read the polling interval for new trigger templates, in whole minutes."""
    value = config.get("automation_trigger_poll_minutes", 10)
    if isinstance(value, bool) or not isinstance(value, int) or not 10 <= value <= 240:
        raise ValueError("automation_trigger_poll_minutes must be an integer from 10 to 240")
    return value


def normalize_session_title_instructions(raw: object, *, source: str) -> str | None:
    """Validate custom title guidance from the server config or a user setting.

    Invalid values fail open to the default title prompt so a typo can never
    prevent a user turn from starting.

    :param raw: Candidate guidance, e.g. ``"Prefix titles with the date."``.
    :param source: Where the value came from, used in warnings, e.g.
        ``"server config session_title_instructions"``.
    :returns: Stripped instructions, or ``None`` when unset or invalid.
    """
    if raw is None:
        return None
    if not isinstance(raw, str):
        logger.warning("%s must be a string — using default title instructions", source)
        return None
    value = raw.strip()
    if not value:
        return None
    if len(value) > SESSION_TITLE_INSTRUCTIONS_MAX_CHARS:
        logger.warning(
            "%s exceeds %d characters — using default title instructions",
            source,
            SESSION_TITLE_INSTRUCTIONS_MAX_CHARS,
        )
        return None
    return value


def session_title_instructions(config: Mapping[str, Any]) -> str | None:
    """Return validated additional guidance for automatic session titles.

    The setting is server-owned metadata rather than part of an agent spec.

    :param config: Loaded server config containing the optional
        ``session_title_instructions`` top-level key.
    :returns: Stripped custom instructions, or ``None`` when unset or invalid.
    """
    return normalize_session_title_instructions(
        config.get(SESSION_TITLE_INSTRUCTIONS_KEY),
        source=f"server config {SESSION_TITLE_INSTRUCTIONS_KEY}",
    )


@dataclass(frozen=True)
class PickerCuration:
    """Which agents the New Chat picker offers, and which one it starts on.

    Display only: see "Curating the New Chat picker" in ``deploy/README.md``.

    :param restrict_to_agent_names: Names the picker may show. Empty means no
        restriction, which is the default.
    :param default_agent_name: Name a fresh New Chat pre-selects, or ``None``.
        A user's remembered pick still wins; this only decides where someone
        with no history starts.
    """

    restrict_to_agent_names: tuple[str, ...] = ()
    default_agent_name: str | None = None

    @property
    def restricted(self) -> bool:
        """Whether the picker is limited to a named set."""
        return bool(self.restrict_to_agent_names)

    def config(self) -> dict[str, Any]:
        """Return the public picker block surfaced by ``GET /v1/info``."""
        return {
            "restrict_to_agent_names": list(self.restrict_to_agent_names),
            "default_agent_name": self.default_agent_name,
        }


def load_picker_curation(config: Mapping[str, Any]) -> PickerCuration:
    """Read the New Chat picker's display curation from the server config.

    Both keys fail open: a malformed value logs and is ignored rather than
    emptying a deployment's picker over a typo. A default outside a non-empty
    allowlist is dropped, since it could never be selected.

    :param config: Loaded server config carrying the optional
        ``restrict_to_agent_names`` and ``default_agent_name`` keys.
    :returns: The curation, empty when neither key is set.
    """
    raw_names = config.get(RESTRICT_TO_AGENT_NAMES_KEY)
    # Each element has to be a string too: ``[42]`` would otherwise become an
    # active restriction on ``"42"`` that matches nothing.
    elements = raw_names if isinstance(raw_names, list) else [raw_names]
    if raw_names is not None and not all(isinstance(item, str) for item in elements):
        logger.warning(
            "server config %s must be a name or a list of names — ignoring it",
            RESTRICT_TO_AGENT_NAMES_KEY,
        )
        raw_names = None
    # Order is the operator's: the picker shows a restricted roster in the
    # order it was configured, so a deployment can put its own agent first.
    names: tuple[str, ...] = tuple(dict.fromkeys(config_str_list(raw_names)))

    raw_default = config.get(DEFAULT_AGENT_NAME_KEY)
    default: str | None = None
    if raw_default is not None:
        if not isinstance(raw_default, str):
            logger.warning(
                "server config %s must be a string — ignoring it", DEFAULT_AGENT_NAME_KEY
            )
        else:
            default = raw_default.strip() or None
    if default is not None and names and default not in names:
        logger.warning(
            "server config %s is %r, which %s does not offer — ignoring the default",
            DEFAULT_AGENT_NAME_KEY,
            default,
            RESTRICT_TO_AGENT_NAMES_KEY,
        )
        default = None
    return PickerCuration(restrict_to_agent_names=names, default_agent_name=default)


def _config_positive_int(key: str, default: int) -> int:
    """Read a positive-int setting from the server config, else *default*.

    A missing, non-numeric, or non-positive value falls back to *default*
    rather than crashing — the config file is operator-editable and a typo
    should degrade to the safe built-in limit, not take the server down.

    :param key: Top-level config key, e.g. ``"copy_max_files"``.
    :param default: Value used when the key is absent or invalid.
    :returns: The configured positive int, or *default*.
    """
    raw = load_server_config().get(key)
    if raw is None:
        return default
    try:
        value = int(raw)
    except (TypeError, ValueError):
        logger.warning("server config %s=%r is not an int — using default %d", key, raw, default)
        return default
    if value <= 0:
        logger.warning(
            "server config %s=%d is not positive — using default %d", key, value, default
        )
        return default
    return value


def copy_file_count_limit() -> int:
    """Max number of files a single copy-at-spawn request may copy.

    Config key ``copy_max_files``; defaults to
    :data:`omnigent.runtime.content_resolver.MAX_COPY_FILES`.
    """
    from omnigent.runtime.content_resolver import MAX_COPY_FILES

    return _config_positive_int("copy_max_files", MAX_COPY_FILES)


def copy_total_bytes_limit() -> int:
    """Max summed byte size a single copy-at-spawn request may copy.

    Config key ``copy_max_total_bytes``; defaults to
    :data:`omnigent.runtime.content_resolver.MAX_COPY_TOTAL_BYTES`.
    """
    from omnigent.runtime.content_resolver import MAX_COPY_TOTAL_BYTES

    return _config_positive_int("copy_max_total_bytes", MAX_COPY_TOTAL_BYTES)


def image_compression_concurrency() -> int:
    """Max concurrent image uploads that materialize + decode in memory.

    Bounds server peak upload memory (each holds up to the image cap in raw
    bytes plus a decoded bitmap). Config key ``image_compression_concurrency``;
    defaults to
    :data:`omnigent.runtime.content_resolver.MAX_IMAGE_COMPRESSION_CONCURRENCY`.
    Raise it on instances with more memory headroom.
    """
    from omnigent.runtime.content_resolver import MAX_IMAGE_COMPRESSION_CONCURRENCY

    return _config_positive_int("image_compression_concurrency", MAX_IMAGE_COMPRESSION_CONCURRENCY)


def terminal_file_upload_concurrency() -> int:
    """Max files sent to terminals that one server process holds in memory at once.

    At the 10 MB per-file cap each holds about 61 MB at its peak: the file, its
    base64 body, and the tunnel frame's JSON. At the default of 2 that is about
    120 MB per process; multiply by workers and replicas. A session and a user
    each hold at most one. Config key
    ``terminal_file_upload_concurrency``; defaults to 2.
    """
    return _config_positive_int("terminal_file_upload_concurrency", 2)


def filesystem_attachment_upload_limit() -> int:
    """Max byte size of a single filesystem attachment.

    Config key ``filesystem_attachment_max_bytes``; defaults to
    :data:`omnigent.inner.native_attachments.MAX_FILESYSTEM_ATTACHMENT_UPLOAD_BYTES`.
    """
    from omnigent.inner.native_attachments import MAX_FILESYSTEM_ATTACHMENT_UPLOAD_BYTES

    return _config_positive_int(
        "filesystem_attachment_max_bytes", MAX_FILESYSTEM_ATTACHMENT_UPLOAD_BYTES
    )


def filesystem_attachment_file_limit() -> int:
    """Max number of filesystem attachments one session may hold.

    Config key ``filesystem_attachment_max_files``; defaults to
    :data:`omnigent.inner.native_attachments.MAX_SESSION_FILESYSTEM_ATTACHMENTS`.
    """
    from omnigent.inner.native_attachments import MAX_SESSION_FILESYSTEM_ATTACHMENTS

    return _config_positive_int(
        "filesystem_attachment_max_files", MAX_SESSION_FILESYSTEM_ATTACHMENTS
    )


def filesystem_attachment_total_bytes_limit() -> int:
    """Max summed bytes of filesystem attachments per session.

    Config key ``filesystem_attachment_max_total_bytes``; defaults to
    :data:`omnigent.inner.native_attachments.MAX_SESSION_FILESYSTEM_ATTACHMENT_BYTES`.
    """
    from omnigent.inner.native_attachments import MAX_SESSION_FILESYSTEM_ATTACHMENT_BYTES

    return _config_positive_int(
        "filesystem_attachment_max_total_bytes", MAX_SESSION_FILESYSTEM_ATTACHMENT_BYTES
    )


def filesystem_attachment_denied_extensions() -> frozenset[str]:
    """Extensions a deployment refuses to materialize, beyond the allowlist.

    Config key ``filesystem_attachment_denied_extensions``, a list of
    extensions with or without the leading dot (``[".zip", "docx"]``).
    Lets an operator narrow the built-in allowlist (e.g. deny archives
    while still accepting office documents) without a code change.
    Unparseable entries are skipped rather than failing the upload path.
    """
    raw = load_server_config().get("filesystem_attachment_denied_extensions")
    if raw is None:
        return frozenset()
    if not isinstance(raw, list):
        logger.warning(
            "server config filesystem_attachment_denied_extensions=%r is not a list, ignoring",
            raw,
        )
        return frozenset()
    denied: set[str] = set()
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            logger.warning(
                "server config filesystem_attachment_denied_extensions entry %r is not a "
                "non-empty string, skipping",
                entry,
            )
            continue
        value = entry.strip().lower()
        denied.add(value if value.startswith(".") else f".{value}")
    return frozenset(denied)


def parse_filesystem_attachment_policy(raw: object) -> FilesystemAttachmentPolicy:
    """Build the filesystem attachment policy from a configured value.

    ``None`` keeps the default extensions. A list replaces them, with or
    without leading dots (``[".gz", "har"]``), and ``[]`` delivers nothing as
    a file. ``"*"``, alone or as a list entry, adds the default extensions and
    every other file that can't be inlined. An unusable value keeps the
    defaults, so a typo cannot turn off attachments that worked before.

    :param raw: The configured value, e.g. ``"*"`` or ``[".zip", ".gz"]``.
    :returns: The policy the upload route applies.
    """
    from omnigent.inner.native_attachments import (
        DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS,
        DEFAULT_FILESYSTEM_ATTACHMENT_POLICY,
        FilesystemAttachmentPolicy,
    )

    if raw is None:
        return DEFAULT_FILESYSTEM_ATTACHMENT_POLICY
    entries = [raw] if isinstance(raw, str) else raw
    if not isinstance(entries, list):
        logger.warning(
            "filesystem_attachment_allowed_extensions=%r is not a list, using the defaults",
            raw,
        )
        return DEFAULT_FILESYSTEM_ATTACHMENT_POLICY
    extensions: set[str] = set()
    all_types = False
    for entry in entries:
        if not isinstance(entry, str) or not entry.strip():
            logger.warning(
                "filesystem_attachment_allowed_extensions entry %r is not a "
                "non-empty string, skipping",
                entry,
            )
            continue
        value = entry.strip().lower()
        if value == "*":
            all_types = True
            continue
        extension = value if value.startswith(".") else f".{value}"
        if PurePath(f"file{extension}").suffix != extension:
            # Files match on their last extension only, so ".tar.gz" would match nothing.
            logger.warning(
                "filesystem_attachment_allowed_extensions entry %r is not a single "
                "extension such as '.gz', skipping",
                entry,
            )
            continue
        extensions.add(extension)
    if entries and not extensions and not all_types:
        logger.warning(
            "filesystem_attachment_allowed_extensions=%r has no usable entry, using the defaults",
            raw,
        )
        return DEFAULT_FILESYSTEM_ATTACHMENT_POLICY
    if all_types:
        extensions |= DEFAULT_FILESYSTEM_ATTACHMENT_EXTENSIONS
    return FilesystemAttachmentPolicy(extensions=frozenset(extensions), all_types=all_types)


def filesystem_attachment_policy() -> FilesystemAttachmentPolicy:
    """Which uploads this deployment delivers through native filesystem tools.

    Config key ``filesystem_attachment_allowed_extensions``; see
    :func:`parse_filesystem_attachment_policy` for the accepted values.
    """
    return parse_filesystem_attachment_policy(
        load_server_config().get("filesystem_attachment_allowed_extensions")
    )


def _normalize_harness_id(harness: str) -> str:
    """Map aliases and executor-type spellings (e.g. ``claude_sdk``) to dispatch harness id."""
    from omnigent.harness_aliases import canonicalize_harness
    from omnigent.onboarding.provider_config import _EXECUTOR_TYPE_HARNESS_ALIASES

    canonical = canonicalize_harness(harness) or harness
    return _EXECUTOR_TYPE_HARNESS_ALIASES.get(canonical, canonical)


def parse_allowed_harnesses(raw: object) -> frozenset[str] | None:
    """Normalize a configured ``allowed_harnesses`` value.

    ``None`` means unrestricted. An empty collection fails closed (allows no
    harnesses). Any malformed non-``None`` value also fails closed rather than
    silently opening every harness.

    :param raw: ``None`` or an iterable of harness ids, e.g.
        ``["claude-native", "codex-native"]``.
    :returns: Canonicalized ``frozenset`` of allowed harness ids, or ``None``
        when unrestricted.
    """
    if raw is None:
        return None
    if isinstance(raw, (str, bytes, Mapping)) or not isinstance(raw, Iterable):
        logger.warning(
            "allowed_harnesses=%r is not a collection of harness ids; failing closed",
            raw,
        )
        return frozenset()

    allowed: set[str] = set()
    for entry in raw:
        if not isinstance(entry, str) or not entry.strip():
            logger.warning(
                "allowed_harnesses entry %r is not a non-empty string; failing closed",
                entry,
            )
            return frozenset()
        allowed.add(_normalize_harness_id(entry.strip()))
    return frozenset(allowed)


_RESOLVED_ALLOWED_HARNESSES_SENTINEL = object()


def resolve_allowed_harnesses_from_state(state: Any) -> frozenset[str] | None:
    """Return the active harness allowlist from an ``app.state`` object, or ``None``.

    Fails closed (returns an empty ``frozenset``) if the configured resolver
    raises an error.
    """
    getter = getattr(state, "allowed_harnesses", None)
    if getter is None:
        return None
    try:
        resolved = getter()
    except Exception:
        logger.exception("allowed_harnesses resolver failed; failing closed")
        return frozenset()
    if resolved is None or isinstance(resolved, frozenset):
        return resolved
    return parse_allowed_harnesses(resolved)


def resolve_allowed_harnesses(request: Any) -> frozenset[str] | None:
    """Return the active harness allowlist for *request*, or ``None`` if unrestricted.

    Caches the resolved policy on ``request.state`` so a dynamic callable is
    evaluated at most once per request, and fails closed on error.
    """
    req_state = getattr(request, "state", None)
    if req_state is not None:
        cached = getattr(
            req_state, "_resolved_allowed_harnesses", _RESOLVED_ALLOWED_HARNESSES_SENTINEL
        )
        if cached is not _RESOLVED_ALLOWED_HARNESSES_SENTINEL:
            return cast("frozenset[str] | None", cached)
    app = getattr(request, "app", None)
    resolved = resolve_allowed_harnesses_from_state(getattr(app, "state", None))
    if req_state is not None:
        with contextlib.suppress(Exception):
            req_state._resolved_allowed_harnesses = resolved
    return resolved


def filter_harnesses_in_allowlist(
    allowed: frozenset[str] | None, candidates: Iterable[str]
) -> tuple[str, ...]:
    """Filter *candidates* to those permitted by *allowed* (``None`` admits all)."""
    if allowed is None:
        return tuple(candidates)

    return tuple(
        candidate for candidate in candidates if _normalize_harness_id(candidate) in allowed
    )


def filter_allowed_harnesses(request: Any, candidates: Iterable[str]) -> tuple[str, ...]:
    """Filter *candidates* to those permitted by *request*'s harness allowlist."""
    return filter_harnesses_in_allowlist(resolve_allowed_harnesses(request), candidates)


def effective_spec_harness(spec: Any, root_spec: Any | None = None) -> str | None:
    """Resolve a spec head's effective harness matching ``_resolve_harness_impl`` fallback.

    Order: head ``executor.config.harness`` -> root ``executor.config.harness`` ->
    head ``_spec_harness(spec)`` (executor type).
    """
    from omnigent.server.routes._sessions.helpers import _spec_harness

    node_cfg = getattr(getattr(spec, "executor", None), "config", None)
    if isinstance(node_cfg, dict) and node_cfg.get("harness"):
        return str(node_cfg["harness"])
    if root_spec is not None and root_spec is not spec:
        root_cfg = getattr(getattr(root_spec, "executor", None), "config", None)
        if isinstance(root_cfg, dict) and root_cfg.get("harness"):
            return str(root_cfg["harness"])
    return _spec_harness(spec)


def require_harness_in_allowlist(allowed: frozenset[str] | None, harness: str | None) -> None:
    """Raise HTTP 400 if *harness* is not permitted by *allowed*.

    A missing/unresolvable *harness* fails closed when an allowlist is active.
    """
    if allowed is None:
        return
    from omnigent.errors import ErrorCode, OmnigentError

    if not harness:
        raise OmnigentError(
            "Cannot determine session harness to verify against the server's harness allowlist",
            code=ErrorCode.INVALID_INPUT,
        )
    canonical = _normalize_harness_id(harness)
    if canonical not in allowed:
        permitted = ", ".join(sorted(allowed)) if allowed else "none"
        raise OmnigentError(
            f"Harness {canonical!r} is not allowed on this server (allowed: {permitted})",
            code=ErrorCode.INVALID_INPUT,
        )


def require_wrapper_label_allowed(
    allowed: frozenset[str] | None,
    labels: Mapping[str, str] | None,
) -> None:
    """Enforce *allowed* against a caller- or session-supplied ``omnigent.wrapper`` label.

    Native terminal initialization selects a native CLI runtime from
    ``omnigent.wrapper`` ahead of the agent spec, so any wrapper label that maps
    to a native coding agent must also satisfy the active harness allowlist.
    """
    if allowed is None or not labels:
        return
    wrapper = labels.get("omnigent.wrapper")
    if not wrapper:
        return
    from omnigent.native.native_coding_agents import native_coding_agent_for_wrapper_label

    native_agent = native_coding_agent_for_wrapper_label(wrapper)
    if native_agent is not None:
        require_harness_in_allowlist(allowed, native_agent.harness)


def require_harness_allowed(request: Any, harness: str | None) -> None:
    """Raise HTTP 400 if *harness* is not permitted by *request*'s allowlist."""
    require_harness_in_allowlist(resolve_allowed_harnesses(request), harness)


def _branding_section(config: Mapping[str, Any]) -> Mapping[str, Any]:
    """Return the ``branding:`` mapping, or ``{}`` when absent/not a map."""
    section = config.get("branding")
    return section if isinstance(section, dict) else {}


def _branding_str(section: Mapping[str, Any], key: str) -> str | None:
    """Return a stripped non-empty branding string for *key*, else None."""
    raw = section.get(key)
    if raw is None:
        return None
    text = str(raw).strip()
    return text or None


def _branding_heading(section: Mapping[str, Any]) -> str | None:
    """Return the heading, preserving an explicit ``""``; None only when unset."""
    if section.get("heading") is None:
        return None
    return str(section["heading"]).strip()


def _branding_powered_by(section: Mapping[str, Any]) -> bool:
    """Whether to show the "Powered by Omnigent" attribution (default True)."""
    value = section.get("powered_by")
    return True if value is None else bool(value)


LOGO_VARIANTS: tuple[str, ...] = ("main", "loading", "favicon")
BRANDING_ASSETS_DIRNAME = "branding-assets"
BRANDING_ASSET_MAX_BYTES = 5 * 1024 * 1024
BRANDING_ASSET_MAX_DIMENSION = 4096
BRANDING_ASSET_MAX_FRAMES = 128
BRANDING_ASSET_MAX_PIXELS = 16 * 1024 * 1024
BRANDING_ASSET_MAX_DECODED_PIXELS = 64 * 1024 * 1024


@dataclass(frozen=True)
class BrandingAsset:
    path: Path
    media_type: str
    content: bytes


@dataclass(frozen=True)
class BrandingSnapshot:
    """Immutable branding metadata and validated assets for one app instance.

    ``server_name`` names this deployment for clients that list several
    servers (the desktop's server list). It is published in the
    ``/.well-known/omnigent.json`` manifest, not in the ``/v1/info``
    branding block, and has no fallback to ``app_name``.
    """

    app_name: str | None
    heading: str | None
    logo_assets: Mapping[str, BrandingAsset]
    powered_by: bool
    server_name: str | None = None

    def config(self) -> dict[str, Any]:
        """Return the public branding block surfaced by ``GET /v1/info``."""
        return {
            "app_name": self.app_name,
            "heading": self.heading,
            "logos": {
                variant: (f"/v1/branding/logo/{variant}" if variant in self.logo_assets else None)
                for variant in LOGO_VARIANTS
            },
            "powered_by": self.powered_by,
        }

    def logo_asset(self, variant: str = "main") -> BrandingAsset | None:
        """Return the already validated asset for *variant*, if configured."""
        return self.logo_assets.get(variant)


_RASTER_FORMATS = {
    ".gif": ("GIF", "image/gif"),
    ".ico": ("ICO", "image/x-icon"),
    ".jpeg": ("JPEG", "image/jpeg"),
    ".jpg": ("JPEG", "image/jpeg"),
    ".png": ("PNG", "image/png"),
    ".webp": ("WEBP", "image/webp"),
}


def _jpeg_ends_at_eof(content: bytes) -> bool:
    if not content.startswith(b"\xff\xd8"):
        return False
    offset = 2
    in_scan = False
    while offset < len(content):
        if in_scan:
            marker_start = content.find(b"\xff", offset)
            if marker_start < 0 or marker_start + 1 >= len(content):
                return False
            offset = marker_start + 1
            while offset < len(content) and content[offset] == 0xFF:
                offset += 1
            if offset >= len(content):
                return False
            marker = content[offset]
            offset += 1
            if marker == 0x00 or 0xD0 <= marker <= 0xD7:
                continue
            in_scan = False
        else:
            if content[offset] != 0xFF:
                return False
            while offset < len(content) and content[offset] == 0xFF:
                offset += 1
            if offset >= len(content):
                return False
            marker = content[offset]
            offset += 1

        if marker == 0xD9:
            return offset == len(content)
        if marker in {0x00, 0x01, 0xD8} or 0xD0 <= marker <= 0xD7:
            return False
        if offset + 2 > len(content):
            return False
        segment_length = int.from_bytes(content[offset : offset + 2], "big")
        if segment_length < 2 or offset + segment_length > len(content):
            return False
        offset += segment_length
        in_scan = marker == 0xDA
    return False


def _gif_ends_at_eof(content: bytes) -> bool:
    if len(content) < 13 or content[:6] not in {b"GIF87a", b"GIF89a"}:
        return False
    offset = 13
    packed = content[10]
    if packed & 0x80:
        offset += 3 * (1 << ((packed & 0x07) + 1))

    def skip_sub_blocks(start: int) -> int | None:
        while start < len(content):
            block_size = content[start]
            start += 1
            if block_size == 0:
                return start
            start += block_size
            if start > len(content):
                return None
        return None

    while offset < len(content):
        block_type = content[offset]
        offset += 1
        if block_type == 0x3B:
            return offset == len(content)
        if block_type == 0x21:
            if offset >= len(content):
                return False
            next_offset = skip_sub_blocks(offset + 1)
        elif block_type == 0x2C:
            if offset + 9 > len(content):
                return False
            descriptor_packed = content[offset + 8]
            offset += 9
            if descriptor_packed & 0x80:
                offset += 3 * (1 << ((descriptor_packed & 0x07) + 1))
            if offset >= len(content):
                return False
            next_offset = skip_sub_blocks(offset + 1)
        else:
            return False
        if next_offset is None:
            return False
        offset = next_offset
    return False


def _container_ends_at_eof(image_format: str, content: bytes) -> bool:
    """Reject bytes a decoder would silently ignore after the image container."""
    if image_format == "PNG":
        offset = 8
        while offset + 12 <= len(content):
            length = int.from_bytes(content[offset : offset + 4], "big")
            chunk_type = content[offset + 4 : offset + 8]
            chunk_end = offset + 12 + length
            if chunk_end > len(content):
                return False
            if chunk_type == b"IEND":
                return length == 0 and chunk_end == len(content)
            offset = chunk_end
        return False
    if image_format == "JPEG":
        return _jpeg_ends_at_eof(content)
    if image_format == "GIF":
        return _gif_ends_at_eof(content)
    if image_format == "WEBP":
        return (
            len(content) >= 12
            and content[:4] == b"RIFF"
            and content[8:12] == b"WEBP"
            and int.from_bytes(content[4:8], "little") + 8 == len(content)
        )
    return False


def _valid_frame_shape(width: int, height: int) -> bool:
    return (
        0 < width <= BRANDING_ASSET_MAX_DIMENSION
        and 0 < height <= BRANDING_ASSET_MAX_DIMENSION
        and width * height <= BRANDING_ASSET_MAX_PIXELS
    )


@dataclass(frozen=True)
class _IcoEntry:
    width: int
    height: int
    payload_start: int
    payload_end: int


def _valid_ico(content: bytes) -> bool:
    from PIL import Image

    if len(content) < 6 or content[:4] != b"\x00\x00\x01\x00":
        return False
    image_count = int.from_bytes(content[4:6], "little")
    directory_end = 6 + image_count * 16
    if image_count <= 0 or image_count > BRANDING_ASSET_MAX_FRAMES or directory_end > len(content):
        return False

    entries: list[_IcoEntry] = []
    for index in range(image_count):
        entry = 6 + index * 16
        width = content[entry] or 256
        height = content[entry + 1] or 256
        color_count = content[entry + 2]
        reserved = content[entry + 3]
        planes = int.from_bytes(content[entry + 4 : entry + 6], "little")
        bit_count = int.from_bytes(content[entry + 6 : entry + 8], "little")
        payload_size = int.from_bytes(content[entry + 8 : entry + 12], "little")
        payload_start = int.from_bytes(content[entry + 12 : entry + 16], "little")
        payload_end = payload_start + payload_size
        if (
            color_count != 0
            or reserved != 0
            or planes not in {0, 1}
            or bit_count not in {0, 32}
            or not _valid_frame_shape(width, height)
            or payload_size <= 0
            or payload_start < directory_end
            or payload_end > len(content)
        ):
            return False
        entries.append(_IcoEntry(width, height, payload_start, payload_end))

    cursor = directory_end
    for entry in sorted(entries, key=lambda item: item.payload_start):
        if entry.payload_start != cursor:
            return False
        cursor = entry.payload_end
    if cursor != len(content):
        return False

    decoded_pixels = 0
    for entry in entries:
        payload = content[entry.payload_start : entry.payload_end]
        if not payload.startswith(b"\x89PNG\r\n\x1a\n") or not _container_ends_at_eof(
            "PNG", payload
        ):
            return False
        with Image.open(BytesIO(payload)) as image:
            if (
                image.format != "PNG"
                or image.size != (entry.width, entry.height)
                or int(getattr(image, "n_frames", 1)) != 1
            ):
                return False
            image.verify()
        with Image.open(BytesIO(payload)) as image:
            image.load()
        decoded_pixels += entry.width * entry.height
        if decoded_pixels > BRANDING_ASSET_MAX_DECODED_PIXELS:
            return False
    return True


def _raster_media_type(path: Path, content: bytes) -> str | None:
    from PIL import Image, ImageSequence, UnidentifiedImageError

    expected = _RASTER_FORMATS.get(path.suffix.lower())
    if expected is None:
        return None
    expected_format, media_type = expected
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            if expected_format == "ICO":
                return media_type if _valid_ico(content) else None
            with Image.open(BytesIO(content)) as image:
                if image.format != expected_format or not _valid_frame_shape(*image.size):
                    return None
                frame_count = int(getattr(image, "n_frames", 1))
                if (
                    frame_count <= 0
                    or frame_count > BRANDING_ASSET_MAX_FRAMES
                    or image.width * image.height * frame_count > BRANDING_ASSET_MAX_DECODED_PIXELS
                ):
                    return None
                image.verify()
            with Image.open(BytesIO(content)) as image:
                decoded_pixels = 0
                for decoded_frames, frame in enumerate(ImageSequence.Iterator(image), start=1):
                    if not _valid_frame_shape(*frame.size):
                        return None
                    decoded_pixels += frame.width * frame.height
                    if (
                        decoded_frames > BRANDING_ASSET_MAX_FRAMES
                        or decoded_pixels > BRANDING_ASSET_MAX_DECODED_PIXELS
                    ):
                        return None
                    frame.load()
    except (
        Image.DecompressionBombError,
        Image.DecompressionBombWarning,
        OSError,
        SyntaxError,
        UnidentifiedImageError,
        ValueError,
    ):
        return None
    return media_type if _container_ends_at_eof(expected_format, content) else None


def _validated_image(path: Path) -> BrandingAsset | None:
    try:
        size = path.stat().st_size
        if size <= 0 or size > BRANDING_ASSET_MAX_BYTES:
            return None
        content = path.read_bytes()
    except OSError:
        return None
    if len(content) != size:
        return None
    media_type = _raster_media_type(path, content)
    if media_type is None:
        return None
    return BrandingAsset(path=path, media_type=media_type, content=content)


def _branding_assets_dir() -> Path:
    """Return the dedicated branding-assets directory for the resolved config."""
    config_path = resolve_config_path()
    config_dir = config_path.parent if config_path is not None else resolve_data_dir()
    return config_dir / BRANDING_ASSETS_DIRNAME


def _resolve_branding_asset(
    name: str,
    *,
    assets_dir: Path,
    validated_assets: dict[Path, BrandingAsset | None],
) -> BrandingAsset | None:
    """Resolve a validated image below the dedicated branding-assets directory."""
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts:
        logger.warning("branding.logo %r escapes %s — ignoring", name, assets_dir)
        return None
    if assets_dir.is_symlink():
        logger.warning("branding assets directory %s is a symlink — ignoring", assets_dir)
        return None
    try:
        assets_root = assets_dir.resolve(strict=True)
        path = assets_root.joinpath(relative)
        for parent in (path, *path.parents):
            if parent == assets_root.parent:
                break
            if parent.is_symlink():
                logger.warning("branding.logo %r traverses a symlink — ignoring", name)
                return None
        resolved = path.resolve(strict=True)
        resolved.relative_to(assets_root)
    except (FileNotFoundError, OSError, ValueError):
        logger.warning(
            "branding.logo %r is outside or missing from %s — ignoring", name, assets_dir
        )
        return None
    if not resolved.is_file():
        return None
    if resolved in validated_assets:
        return validated_assets[resolved]
    asset = validated_assets[resolved] = _validated_image(resolved)
    if asset is None:
        logger.warning("branding.logo %r is not a supported image — ignoring", name)
        return None
    return asset


def _branding_logo_names(section: Mapping[str, Any]) -> dict[str, str]:
    """Map logo variant to filename from ``branding.logo`` (a bare string sets ``main``)."""
    raw = section.get("logo")
    if isinstance(raw, str):
        name = raw.strip()
        return {"main": name} if name else {}
    if isinstance(raw, dict):
        names: dict[str, str] = {}
        for variant in LOGO_VARIANTS:
            value = raw.get(variant)
            if isinstance(value, str) and value.strip():
                names[variant] = value.strip()
        return names
    return {}


def load_branding_snapshot(config: Mapping[str, Any] | None = None) -> BrandingSnapshot:
    """Load and validate branding once for a single application instance."""
    loaded_config = load_server_config() if config is None else config
    section = _branding_section(loaded_config)
    assets_dir = _branding_assets_dir()
    validated_assets: dict[Path, BrandingAsset | None] = {}
    logo_assets: dict[str, BrandingAsset] = {}
    for variant, name in _branding_logo_names(section).items():
        asset = _resolve_branding_asset(
            name,
            assets_dir=assets_dir,
            validated_assets=validated_assets,
        )
        if asset is not None:
            logo_assets[variant] = asset
    return BrandingSnapshot(
        app_name=_branding_str(section, "app_name"),
        heading=_branding_heading(section),
        logo_assets=MappingProxyType(logo_assets),
        powered_by=_branding_powered_by(section),
        server_name=_branding_str(section, "server_name"),
    )


def branding_logo_asset(variant: str = "main") -> BrandingAsset | None:
    """Resolve the configured, validated image asset for *variant*."""
    return load_branding_snapshot().logo_asset(variant)


def branding_config() -> dict[str, Any]:
    """Branding block surfaced by ``GET /v1/info`` for the web UI."""
    return load_branding_snapshot().config()


def read_only_code_hosts(config: Mapping[str, Any]) -> tuple[str, ...]:
    """Host patterns whose pull requests this server serves read-only.

    :param config: Loaded server config with the optional ``read_only_code_hosts`` key, a
        list of host names where ``*`` matches any run of characters, such as
        ``["*.code.example.com"]``. Their pull requests can be read, but they offer no write
        capabilities and the server refuses their writes. A URL or a path isn't a host name
        and is ignored.
    """
    from omnigent.server.read_only_code_hosts import is_host_pattern, parse_patterns

    raw = config.get("read_only_code_hosts")
    if "read_only_code_hosts" in config and not isinstance(raw, list):
        logger.warning("server config read_only_code_hosts=%r is not a list, ignoring", raw)
        return ()
    for entry in raw or ():
        if not is_host_pattern(entry):
            logger.warning(
                "server config read_only_code_hosts entry %r is not a host name, such as "
                "code.example.com, ignoring",
                entry,
            )
    return parse_patterns(raw)

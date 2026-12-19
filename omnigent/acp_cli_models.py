"""Pre-launch model listings for vendor CLIs that print their catalog as text.

Grok Build (``grok models``) prints a bullet list rather than JSON::

    Default model: grok-4.6

    Available models:
      * grok-4.6 (default)
      - grok-4.5

:func:`parse_cli_model_list` turns that into the host's picker rows
(``{"id", "displayName", "isDefault"}``), the shape every
``_handle_model_options`` branch returns.
"""

from __future__ import annotations

import re
import subprocess
import threading
import time

from omnigent.acp_cli_harnesses import ACP_CLI_HARNESSES

_MODEL_LIST_TIMEOUT_S = 15.0
# The picker polls every 15s while Grok Build is selected; the catalog rarely changes.
_GROK_CACHE_TTL_S = 300.0
_grok_cache: dict[str, tuple[float, list[dict[str, object]]]] = {}
_grok_cache_lock = threading.Lock()
_DEFAULT_HEADER = re.compile(r"^default model:\s*(\S+)", re.IGNORECASE)
_BULLET = re.compile(r"^\s*([*\-•])\s+(\S+)(.*)$")
_DEFAULT_MARK = re.compile(r"\(default\)", re.IGNORECASE)


def parse_cli_model_list(text: str) -> list[dict[str, object]]:
    """Parse a CLI's bullet-list model catalog into picker rows.

    The default comes from a ``Default model:`` header, else a ``(default)``
    mark, else the ``*`` (current) bullet. Notice lines and headings are skipped.

    :param text: The command's stdout, e.g. the ``grok models`` listing above.
    :returns: Rows ``{"id": "grok-4.6", "displayName": "grok-4.6",
        "isDefault": True}``, in listing order without duplicates.
    """
    header_default: str | None = None
    marked_default: str | None = None
    starred: str | None = None
    rows: list[dict[str, object]] = []
    seen: set[str] = set()
    for line in text.splitlines():
        header = _DEFAULT_HEADER.match(line.strip())
        if header is not None:
            header_default = header[1]
            continue
        bullet = _BULLET.match(line)
        if bullet is None:
            continue
        marker, model_id, rest = bullet.groups()
        if model_id in seen:
            continue
        seen.add(model_id)
        if _DEFAULT_MARK.search(rest) and marked_default is None:
            marked_default = model_id
        if marker == "*" and starred is None:
            starred = model_id
        # Anything besides the default mark is the CLI's display name.
        label = _DEFAULT_MARK.sub("", rest).strip().lstrip(":—-").strip()
        rows.append({"id": model_id, "displayName": label or model_id, "isDefault": False})
    default_id = header_default or marked_default or starred
    for row in rows:
        row["isDefault"] = row["id"] == default_id
    return rows


def resolve_acp_cli_executable(harness: str) -> str:
    """Resolve an ACP CLI row's binary the way its session spawn does.

    Precedence: the ``OMNIGENT_<NAME>_PATH`` env override, then the config
    ``harness.<name>.command`` path, then PATH plus the common install dirs.

    :param harness: The :data:`ACP_CLI_HARNESSES` key, e.g. ``"grok"``.
    :returns: The executable path, or the bare binary name as a last resort.
    """
    from omnigent._platform import resolve_cli_binary
    from omnigent.harness_startup_config import (
        config_harness_path_override,
        resolve_harness_path,
    )
    from omnigent.onboarding.provider_config import load_config

    row = ACP_CLI_HARNESSES[harness]
    return (
        resolve_harness_path(harness)
        or config_harness_path_override(harness, load_config())
        or resolve_cli_binary(row.binary)
        or row.binary
    )


def grok_model_options(*, timeout_s: float = _MODEL_LIST_TIMEOUT_S) -> list[dict[str, object]]:
    """List Grok Build's models with ``grok models``, caching a non-empty listing.

    :param timeout_s: Bound on the CLI call.
    :returns: Picker rows; see :func:`parse_cli_model_list`.
    :raises subprocess.SubprocessError: When the CLI fails or times out.
    :raises OSError: When the binary cannot be started.
    """
    executable = resolve_acp_cli_executable("grok")
    with _grok_cache_lock:
        cached = _grok_cache.get(executable)
        if cached is not None and time.monotonic() - cached[0] < _GROK_CACHE_TTL_S:
            return [dict(row) for row in cached[1]]
    completed = subprocess.run(
        [executable, "models"],
        check=True,
        capture_output=True,
        text=True,
        timeout=timeout_s,
        stdin=subprocess.DEVNULL,
    )
    rows = parse_cli_model_list(completed.stdout)
    if rows:
        with _grok_cache_lock:
            _grok_cache[executable] = (time.monotonic(), rows)
    return [dict(row) for row in rows]


def clear_grok_model_cache() -> None:
    """Drop the cached Grok Build listing (tests, and after a ``grok login``)."""
    with _grok_cache_lock:
        _grok_cache.clear()

"""Per-session ``KIMI_CODE_HOME`` builder that injects Omnigent hooks.

Kimi Code reads a single ``config.toml`` at ``$KIMI_CODE_HOME/config.toml``
(default ``~/.kimi-code``) and stores its auth (``oauth/`` + ``credentials/``)
relative to the same home — there is no project-level merge for the ``hooks``
array. To gate a session's tools without mutating the user's global config, the
runner points the launched ``kimi`` process at a session-scoped home that:

- symlinks the user's global home entries (oauth, credentials, …) so login /
  providers keep working — EXCEPT the ``sessions/`` store and its index, which
  stay session-private so the transcript forwarder's wire-log discovery can
  never adopt a parallel session's log — and
- carries a ``config.toml`` that is the user's config text with two Omnigent
  ``[[hooks]]`` appended — a ``PreToolUse`` deny-gate and a ``PermissionRequest``
  read-only surface, both dispatched to :mod:`omnigent.harnesses.kimi_native.hook`.

Outside opted-in CI, appending hooks keeps the user's config byte-for-byte.
CI adds provider-scoped request headers to the private config copy first.
"""

from __future__ import annotations

import contextlib
import logging
import os
import sys
import tomllib
from pathlib import Path

from omnigent.command_text import join_command, toml_basic_string
from omnigent.databricks_ai_gateway import (
    ci_request_tags,
    gateway_request_tag_headers,
    with_ci_request_tags,
)

#: Env var Kimi Code reads to locate its data dir (config.toml + oauth + …).
KIMI_CODE_HOME_ENV_VAR = "KIMI_CODE_HOME"
_CONFIG_FILE = "config.toml"
#: Global-home entries kept session-private instead of symlinked: config.toml
#: is rebuilt with the Omnigent hooks, and the sessions store + its index stay
#: per-session so parallel kimi sessions cannot adopt each other's wire logs.
_PRIVATE_ENTRIES = frozenset({_CONFIG_FILE, "sessions", "session_index.jsonl"})


def with_kimi_ci_request_tags(config_text: str) -> str:
    """Add CI headers to gateway providers in a private Kimi config copy."""
    if not ci_request_tags():
        return config_text
    import tomlkit
    from tomlkit.exceptions import TOMLKitError

    try:
        config = tomlkit.parse(config_text)
    except TOMLKitError:
        logging.getLogger(__name__).warning("Skipping CI tags: invalid Kimi provider config")
        return config_text
    providers = config.get("providers", {})
    if not isinstance(providers, dict):
        return config_text
    changed = False
    models = config.get("models", {})
    for provider_name, provider in list(providers.items()):
        if not isinstance(provider, dict):
            continue
        base_url = provider.get("base_url", provider.get("baseUrl"))
        if not isinstance(base_url, str) or not gateway_request_tag_headers(base_url):
            continue
        # A model URL overrides the provider URL but inherits its headers.
        if isinstance(models, dict) and any(
            isinstance(model, dict)
            and model.get("provider", model.get("providerId")) == provider_name
            and (override := model.get("base_url", model.get("baseUrl")))
            and (not isinstance(override, str) or not gateway_request_tag_headers(override))
            for model in models.values()
        ):
            logging.getLogger(__name__).warning(
                "Skipping CI tags: Kimi provider has a non-gateway model URL override"
            )
            continue
        header_key = "customHeaders" if "customHeaders" in provider else "custom_headers"
        existing = provider.get(header_key, {})
        if not isinstance(existing, dict) or not all(isinstance(name, str) for name in existing):
            continue
        if isinstance(provider, tomlkit.items.InlineTable):
            # Rebuild parsed inline tables so new fields receive comma separators.
            inline_provider = tomlkit.inline_table()
            for name, value in provider.items():
                inline_provider[name] = value
            providers[provider_name] = inline_provider
            provider = inline_provider
        provider[header_key] = with_ci_request_tags(existing)
        changed = True
    if not changed:
        return config_text
    try:
        rendered = tomlkit.dumps(config)
        tomllib.loads(rendered)
    except (TOMLKitError, TypeError, ValueError):
        logging.getLogger(__name__).warning(
            "Skipping CI tags: could not serialize Kimi provider config"
        )
        return config_text
    return rendered


def resolve_user_kimi_home() -> Path:
    """Return the user's global Kimi Code home.

    Mirrors kimi's own ``resolveKimiHome``: ``$KIMI_CODE_HOME`` when set, else
    ``~/.kimi-code``.

    :returns: The resolved home path (may not exist if the user never ran kimi).
    """
    env = os.environ.get(KIMI_CODE_HOME_ENV_VAR)
    if env:
        return Path(env)
    return Path.home() / ".kimi-code"


def render_kimi_hooks_toml(*, bridge_dir: Path, python_executable: str | None = None) -> str:
    """Render the two Omnigent ``[[hooks]]`` entries as TOML text.

    Both hooks dispatch to :mod:`omnigent.harnesses.kimi_native.hook` with the bridge
    dir baked into the command (no secrets on the command line — the hook reads
    the server URL / auth / session id from the bridge's ``hook_config.json``).

    :param bridge_dir: The kimi-native bridge dir the hook commands read.
    :param python_executable: Interpreter to run the hook module; ``None`` uses
        :data:`sys.executable` (the runner's interpreter, which has omnigent).
    :returns: TOML text starting with a leading newline, safe to append.
    """
    python = python_executable or sys.executable

    # ``-I`` (isolated mode) is REQUIRED, not cosmetic: kimi runs the hook with
    # ``cwd`` set to the session workspace, and ``python -m`` puts cwd on
    # ``sys.path[0]``. A workspace that contains its own ``omnigent/`` directory
    # (another checkout, a vendored copy) would otherwise shadow the installed
    # package and the hook dies on ``ImportError`` before it can POST — so the
    # approval card never publishes. ``-I`` drops cwd + PYTHONPATH + user-site
    # from the path, importing only the interpreter's own omnigent. Mirrors
    # claude-native's ``python -I -m omnigent.harnesses.claude_native.hook``.
    def hook_command(verb: str) -> str:
        return join_command(
            [
                python,
                "-I",
                "-m",
                "omnigent.harnesses.kimi_native.hook",
                verb,
                "--bridge-dir",
                str(bridge_dir),
            ]
        )

    pre = hook_command("evaluate-policy")
    perm = hook_command("permission-request")
    # No ``matcher`` → matches every tool. Commands are TOML basic strings.
    #
    # ``timeout`` is required: kimi's DEFAULT_HOOK_TIMEOUT_SECONDS is 30s, which
    # would kill the permission hook while it long-polls the web verdict (so the
    # injected Approve/Deny keystroke never lands) and could sever a slow policy
    # evaluate. Pin both to kimi's 600s ceiling — the longest the human may take
    # to answer the card — after which kimi's own TUI prompt stands.
    return (
        "\n"
        "# --- Omnigent native hooks (auto-generated; do not edit) ---\n"
        "[[hooks]]\n"
        'event = "PreToolUse"\n'
        f"command = {toml_basic_string(pre)}\n"
        "timeout = 600\n"
        "\n"
        "[[hooks]]\n"
        'event = "PermissionRequest"\n'
        f"command = {toml_basic_string(perm)}\n"
        "timeout = 600\n"
    )


def build_kimi_session_home(
    session_home: Path,
    *,
    bridge_dir: Path,
    python_executable: str | None = None,
) -> dict[str, str]:
    """Materialize a session-scoped ``KIMI_CODE_HOME`` with Omnigent hooks.

    Symlinks every entry of the user's global kimi home into *session_home*
    except ``config.toml`` (rebuilt below with the Omnigent hooks) and the
    ``sessions`` store + ``session_index.jsonl`` (kept session-private so
    parallel kimi sessions cannot adopt each other's wire logs), then writes a
    ``config.toml`` that is the user's config plus the Omnigent hooks.
    Best-effort and idempotent: re-running rewrites ``config.toml`` and leaves
    existing symlinks in place.

    :param session_home: Directory to use as the session's ``KIMI_CODE_HOME``.
    :param bridge_dir: The kimi-native bridge dir the hook commands read.
    :param python_executable: Interpreter for the hook commands (see
        :func:`render_kimi_hooks_toml`).
    :returns: ``{"KIMI_CODE_HOME": str(session_home)}`` to merge into the
        launched kimi process env.
    """
    session_home.mkdir(parents=True, exist_ok=True)
    with contextlib.suppress(OSError):
        os.chmod(session_home, 0o700)

    user_home = resolve_user_kimi_home()
    base_config = ""
    if user_home.is_dir():
        for entry in user_home.iterdir():
            if entry.name in _PRIVATE_ENTRIES:
                continue
            link = session_home / entry.name
            if link.exists() or link.is_symlink():
                continue
            with contextlib.suppress(OSError):
                link.symlink_to(entry)
        with contextlib.suppress(OSError):
            base_config = (user_home / _CONFIG_FILE).read_text(encoding="utf-8")

    # Drop stale global-store symlinks from a session home built before the
    # sessions store went private, then ensure the private store exists.
    for name in ("sessions", "session_index.jsonl"):
        link = session_home / name
        if link.is_symlink():
            with contextlib.suppress(OSError):
                link.unlink()
    with contextlib.suppress(OSError):
        (session_home / "sessions").mkdir(exist_ok=True)

    hooks = render_kimi_hooks_toml(bridge_dir=bridge_dir, python_executable=python_executable)
    # Ensure a clean separation if the user's config has no trailing newline.
    if base_config and not base_config.endswith("\n"):
        base_config += "\n"
    (session_home / _CONFIG_FILE).write_text(
        with_kimi_ci_request_tags(base_config) + hooks, encoding="utf-8"
    )

    return {KIMI_CODE_HOME_ENV_VAR: str(session_home)}

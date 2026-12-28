"""OpenCode readiness + credential reporting for ``omnigent setup``.

Omnigent stores **no** OpenCode credentials: OpenCode owns provider auth via
``opencode auth login`` or ambient provider env vars. OpenCode 2.x keeps
credentials in the ``credential`` table of its SQLite DB
(``~/.local/share/opencode/opencode.db``) and imports a legacy ``auth.json``
once. Amazon Bedrock is the exception: OpenCode loads it from a provider block in
``opencode.json`` or from the AWS credential-chain variables, and the AWS SDK
authenticates at run time. This module reads all of these, read-only and
best-effort, so setup can report which providers are reachable and the runner
can seed per-session data dirs.
"""

from __future__ import annotations

import json
import logging
import os
import stat
from contextlib import suppress
from dataclasses import dataclass
from operator import itemgetter
from pathlib import Path

from omnigent.onboarding.harness_install import OPENCODE_KEY, harness_cli_installed

_logger = logging.getLogger(__name__)
_MAX_CREDENTIAL_ROWS = 10_000
_CredentialRow = tuple[str, str, dict[str, object]]

# Common OpenCode providers → (provider id, display label, env var). The
# provider id matches OpenCode's own id (the ``auth.json`` key and the
# ``provider/model`` prefix in ``opencode models``). Not exhaustive (OpenCode
# resolves many providers from models.dev); this is the set worth surfacing in
# setup, including the ``OPENAI_*`` pair the Databricks-gateway path uses.
_ENV_PROVIDER_VARS: tuple[tuple[str, str, str], ...] = (
    ("openai", "OpenAI", "OPENAI_API_KEY"),
    ("anthropic", "Anthropic", "ANTHROPIC_API_KEY"),
    ("google", "Google Gemini", "GEMINI_API_KEY"),
    ("google", "Google Gemini", "GOOGLE_GENERATIVE_AI_API_KEY"),
    ("groq", "Groq", "GROQ_API_KEY"),
    ("openrouter", "OpenRouter", "OPENROUTER_API_KEY"),
    ("xai", "xAI", "XAI_API_KEY"),
    ("mistral", "Mistral", "MISTRAL_API_KEY"),
    ("deepseek", "DeepSeek", "DEEPSEEK_API_KEY"),
    # OpenCode autoloads Bedrock when any of these AWS credential-chain variables
    # is set; the AWS SDK resolves the actual credential at run time.
    ("amazon-bedrock", "Amazon Bedrock", "AWS_ACCESS_KEY_ID"),
    ("amazon-bedrock", "Amazon Bedrock", "AWS_SECRET_ACCESS_KEY"),
    ("amazon-bedrock", "Amazon Bedrock", "AWS_PROFILE"),
    ("amazon-bedrock", "Amazon Bedrock", "AWS_REGION"),
    ("amazon-bedrock", "Amazon Bedrock", "AWS_BEARER_TOKEN_BEDROCK"),
    ("amazon-bedrock", "Amazon Bedrock", "AWS_WEB_IDENTITY_TOKEN_FILE"),
    ("amazon-bedrock", "Amazon Bedrock", "AWS_CONTAINER_CREDENTIALS_FULL_URI"),
    ("amazon-bedrock", "Amazon Bedrock", "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI"),
)

# AWS credential-chain variables count toward reachability but are not API keys,
# so they are never handed to OpenCode as a ``connect/key`` value.
_NON_KEY_PROVIDER_VARS = frozenset(
    var for provider_id, _label, var in _ENV_PROVIDER_VARS if provider_id == "amazon-bedrock"
)


def opencode_data_dir() -> Path:
    """Return OpenCode's data dir (``Global.Path.data``), honoring ``XDG_DATA_HOME``."""
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    base = Path(xdg) if xdg else Path.home() / ".local" / "share"
    return base / "opencode"


def opencode_auth_path() -> Path:
    """Return OpenCode's legacy ``auth.json`` path for this process's HOME."""
    return opencode_data_dir() / "auth.json"


def opencode_db_path() -> Path | None:
    """Return OpenCode 2.x's SQLite DB path (``OPENCODE_DB`` resolved against the data dir).

    :returns: The DB path, or ``None`` for an in-memory DB.
    """
    override = os.environ.get("OPENCODE_DB", "").strip()
    if override == ":memory:":
        return None
    if override:
        path = Path(override)
        return path if path.is_absolute() else opencode_data_dir() / path
    return opencode_data_dir() / "opencode.db"


def _v2_credential_value(raw: object) -> dict[str, object] | None:
    """Decode a stored v2 credential with a string type."""
    try:
        value = json.loads(raw) if isinstance(raw, str) else None
    except ValueError:
        return None
    if isinstance(value, dict) and isinstance(value.get("type"), str):
        return value
    return None


def _legacy_auth_entry(value: dict[str, object]) -> dict[str, object] | None:
    """Convert a decoded v2 credential to an auth.json entry."""
    metadata = value.get("metadata") if isinstance(value.get("metadata"), dict) else {}
    if value.get("type") == "key" and isinstance(value.get("key"), str):
        entry: dict[str, object] = {"type": "api", "key": value["key"]}
        strings = {k: v for k, v in metadata.items() if isinstance(v, str)}
        if strings:
            entry["metadata"] = strings
        return entry
    if value.get("type") == "oauth":
        refresh, access, expires = value.get("refresh"), value.get("access"), value.get("expires")
        if not (isinstance(refresh, str) and isinstance(access, str) and isinstance(expires, int)):
            return None
        entry = {"type": "oauth", "refresh": refresh, "access": access, "expires": expires}
        if isinstance(metadata.get("accountID"), str):
            entry["accountId"] = metadata["accountID"]
        if isinstance(metadata.get("enterpriseUrl"), str):
            entry["enterpriseUrl"] = metadata["enterpriseUrl"]
        return entry
    return None


def _v2_credential_rows(db_path: Path | None) -> list[_CredentialRow] | None:
    """Read the credential history with active and newer rows last.

    Args:
        db_path: Optional database path. The default follows OpenCode's settings.

    Returns:
        The rows with an integration ID, an empty list for an absent database
        or table, or None when the full history cannot be read and ordered.
    """
    path = db_path or opencode_db_path()
    if path is None:
        return []
    try:
        if not stat.S_ISREG(path.stat().st_mode):
            return None
    except FileNotFoundError:
        return []
    except OSError:
        return None
    try:
        # Lazy import: some Python builds lack ``_sqlite3``.
        import sqlite3
    except ImportError:
        return None
    try:
        conn = sqlite3.connect(f"{path.resolve().as_uri()}?mode=ro", uri=True, timeout=1.0)
    except (OSError, sqlite3.Error):
        return None
    try:
        # Walk the primary key without filtering. Even unassigned rows count
        # toward the limit, and SQLite never sorts the entire history.
        rows = conn.execute(
            "SELECT integration_id, label, value, COALESCE(active, 0), time_updated"
            " FROM credential ORDER BY id LIMIT ?",
            (_MAX_CREDENTIAL_ROWS + 1,),
        ).fetchall()
    except sqlite3.Error as exc:
        # A v1 database has no credential table. Check the schema only after
        # a SQL error, without retrying a busy database or parsing error text.
        if getattr(exc, "sqlite_errorcode", None) == sqlite3.SQLITE_ERROR:
            with suppress(sqlite3.Error):
                columns = conn.execute("SELECT 1 FROM pragma_table_info('credential') LIMIT 1")
                if columns.fetchone() is None:
                    return []
        _logger.warning("Could not read OpenCode credential history")
        return None
    finally:
        conn.close()
    if len(rows) > _MAX_CREDENTIAL_ROWS:
        _logger.warning("OpenCode credential history exceeds %d rows", _MAX_CREDENTIAL_ROWS)
        return None
    # SQLite permits text in integer columns. Do not rank an invalid row
    # below a key that it may have replaced.
    if any(
        not isinstance(active, int) or not isinstance(updated, int)
        for _integration_id, _label, _raw, active, updated in rows
    ):
        _logger.warning("OpenCode credential history has an invalid active flag or update time")
        return None
    rows.sort(key=itemgetter(3, 4))
    credentials: list[_CredentialRow] = []
    for integration_id, label, raw, _active, _updated in rows:
        if not isinstance(integration_id, str) or not integration_id:
            continue
        value = _v2_credential_value(raw)
        if value is None:
            # Skipping this row could restore a key it replaced.
            _logger.warning("OpenCode credential history has an invalid credential value")
            return None
        credentials.append((integration_id, label if isinstance(label, str) else "", value))
    return credentials


def _v2_auth_entries(rows: list[_CredentialRow]) -> dict[str, dict[str, object]]:
    """Keep the highest priority credential that auth.json can represent."""
    return {
        integration_id: entry
        for integration_id, _label, value in rows
        if (entry := _legacy_auth_entry(value)) is not None
    }


def stored_v2_credentials(db_path: Path | None = None) -> dict[str, dict[str, object]]:
    """Return OpenCode 2.x credentials as legacy ``auth.json`` entries.

    Opens the DB read-only; any missing file, missing table or SQLite error yields ``{}``.
    Rows are ordered so the active (then newest) credential per integration wins.

    :param db_path: DB to read; ``None`` uses :func:`opencode_db_path`.
    :returns: ``{integration_id: entry}``.
    """
    return _v2_auth_entries(_v2_credential_rows(db_path) or [])


# Label OpenCode's own legacy ``auth.json`` import gives an API key.
_KEY_CREDENTIAL_LABEL = "API key"


@dataclass(frozen=True)
class OpenCodeApiKey:
    """A user API key in the shape of OpenCode's ``connect/key`` request.

    :param label: Display label, e.g. ``"API key"``.
    :param key: The secret key.
    :param configuration: Answers to the integration's key form, e.g.
        ``{"resourceName": "my-resource"}`` for Azure; ``None`` when there are none.
    """

    label: str
    key: str
    configuration: dict[str, object] | None = None


def _legacy_api_key(entry: object) -> str | None:
    """Return the key of a legacy ``auth.json`` ``api`` entry.

    ``wellknown`` entries yield ``None`` too: OpenCode's import also registers
    their source, which a bare key cannot reproduce. ``metadata`` is dropped,
    because ``connect/key`` has no field for it.

    :returns: The key, or ``None`` for any other entry.
    """
    if not isinstance(entry, dict) or entry.get("type") != "api":
        return None
    key = entry.get("key")
    return key if isinstance(key, str) else None


def _v2_api_key(label: str, value: dict[str, object]) -> OpenCodeApiKey | None:
    """Return a v2 ``key`` credential value as an :class:`OpenCodeApiKey`.

    ``metadata`` is dropped, because ``connect/key`` has no field for it.

    :returns: The API key, or ``None`` for any other credential type.
    """
    key = value.get("key")
    if value["type"] != "key" or not isinstance(key, str):
        return None
    configuration = value.get("configuration")
    return OpenCodeApiKey(
        label or _KEY_CREDENTIAL_LABEL,
        key,
        configuration if isinstance(configuration, dict) and configuration else None,
    )


@dataclass(frozen=True, repr=False)
class OpenCodeCredentials:
    """Hold both credential formats for one launch without exposing secrets in logs.

    Attributes:
        auth: Entries for the per-session auth.json file.
        api_keys: Only the keys that OpenCode can restore through connect/key.
    """

    auth: dict[str, object]
    api_keys: dict[str, OpenCodeApiKey]


def _legacy_auth_entries() -> dict[str, object]:
    """Read nonempty auth.json entries, ignoring unavailable or invalid files."""
    try:
        data = json.loads(opencode_auth_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {key: entry for key, entry in data.items() if entry}


def user_opencode_credentials(db_path: Path | None = None) -> OpenCodeCredentials:
    """Read the user's legacy and v2 credentials once for both launch steps.

    The active, then newest v2 credential wins. A non-key winner suppresses
    older and legacy keys. In particular, a session must never restore a
    rotating OAuth refresh token through the integration API.

    Args:
        db_path: Optional database path. The default follows OpenCode's settings.

    Returns:
        The seed entries and API keys, both empty when precedence is unknown.
    """
    rows = _v2_credential_rows(db_path)
    if rows is None:
        # A missing or unordered row could supersede even a legacy key.
        return OpenCodeCredentials({}, {})
    auth = _legacy_auth_entries()
    keys: dict[str, OpenCodeApiKey] = {}
    for raw_id, entry in auth.items():
        integration_id = raw_id.rstrip("/")
        key = _legacy_api_key(entry)
        if integration_id and key is not None:
            keys[integration_id] = OpenCodeApiKey(_KEY_CREDENTIAL_LABEL, key)
    for integration_id, label, value in rows:
        api_key = _v2_api_key(label, value)
        if api_key is None:
            keys.pop(integration_id, None)
        else:
            keys[integration_id] = api_key
    auth.update(_v2_auth_entries(rows))
    return OpenCodeCredentials(auth, keys)


def user_opencode_api_keys(db_path: Path | None = None) -> dict[str, OpenCodeApiKey]:
    """Return the user's API keys for a standalone restore."""
    return user_opencode_credentials(db_path).api_keys


def _stored_providers() -> tuple[str, ...]:
    """Return provider IDs with stored credentials in auth.json or the v2 database."""
    return tuple(user_opencode_credentials().auth)


def _env_providers(environ: dict[str, str] | None = None) -> tuple[str, ...]:
    """Return provider labels whose credential env var is present."""
    env = os.environ if environ is None else environ
    seen: list[str] = []
    for _provider_id, label, var in _ENV_PROVIDER_VARS:
        if env.get(var, "").strip() and label not in seen:
            seen.append(label)
    return tuple(seen)


# OpenCode's built-in provider; its free models (e.g. ``opencode/big-pickle``)
# run without any sign-in.
OPENCODE_FREE_PROVIDER_ID = "opencode"


def _configured_providers() -> tuple[str, ...]:
    """Return ``("amazon-bedrock",)`` when the user's ``opencode.json(c)`` declares it.

    OpenCode loads Bedrock from any ``amazon-bedrock`` provider block and lets the
    AWS SDK authenticate at run time, so only the declaration is checked.
    """
    from omnigent.harnesses.opencode_native.provider import maybe_merge_user_provider_config

    providers = maybe_merge_user_provider_config({}).get("providers")
    if isinstance(providers, dict) and isinstance(providers.get("amazon-bedrock"), dict):
        return ("amazon-bedrock",)
    return ()


def reachable_provider_ids(environ: dict[str, str] | None = None) -> frozenset[str]:
    """Return OpenCode provider ids from stored auth, env keys, and AWS profiles.

    Always includes :data:`OPENCODE_FREE_PROVIDER_ID`, whose free models need
    no credential.

    Ids match OpenCode's own (the ``provider/model`` prefix), so callers can
    filter a model list down to what the user can actually authenticate.
    """
    env = os.environ if environ is None else environ
    ids = set(_stored_providers()) | {OPENCODE_FREE_PROVIDER_ID}
    ids.update(_configured_providers())
    for provider_id, _label, var in _ENV_PROVIDER_VARS:
        if env.get(var, "").strip():
            ids.add(provider_id)
    return frozenset(ids)


@dataclass(frozen=True)
class OpenCodeAuthSummary:
    """What setup needs to know about the local OpenCode credentials.

    :param installed: ``opencode`` binary present on ``PATH``.
    :param stored_providers: Provider ids with credentials in ``auth.json``.
    :param env_providers: Provider labels whose credential env var is set.
    :param configured_providers: Provider ids declared in the user's ``opencode.json``.
    """

    installed: bool
    stored_providers: tuple[str, ...]
    env_providers: tuple[str, ...]
    configured_providers: tuple[str, ...] = ()

    @property
    def has_provider(self) -> bool:
        """Whether any provider is reachable (stored credential, env var, or config block)."""
        return bool(self.stored_providers or self.env_providers or self.configured_providers)

    @property
    def ready(self) -> bool:
        """Launchable once the CLI is installed; free models need no provider."""
        return self.installed

    def describe(self) -> str:
        """A short human summary of configured providers, e.g.
        ``"2 stored (anthropic, openai) + env: OpenAI"``.
        """
        parts: list[str] = []
        if self.stored_providers:
            parts.append(
                f"{len(self.stored_providers)} stored ({', '.join(sorted(self.stored_providers))})"
            )
        if self.env_providers:
            parts.append(f"env: {', '.join(self.env_providers)}")
        if self.configured_providers:
            parts.append(f"config: {', '.join(self.configured_providers)}")
        return " · ".join(parts) if parts else "free models only (no provider signed in)"


def opencode_auth_summary() -> OpenCodeAuthSummary:
    """Summarize the local OpenCode credential state for setup display."""
    return OpenCodeAuthSummary(
        installed=harness_cli_installed(OPENCODE_KEY),
        stored_providers=_stored_providers(),
        env_providers=_env_providers(),
        configured_providers=_configured_providers(),
    )

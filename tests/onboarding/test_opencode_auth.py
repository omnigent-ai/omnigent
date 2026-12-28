"""Tests for opencode-native credential reporting (``opencode_auth.py``)."""

from __future__ import annotations

import json
import sqlite3
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

import omnigent.onboarding.opencode_auth as oc
from tests.opencode_v2_fixtures import write_credential_db

# The AWS credential-chain variables OpenCode's Bedrock loader autoloads on.
_AWS_BEDROCK_VARS = (
    "AWS_ACCESS_KEY_ID",
    "AWS_SECRET_ACCESS_KEY",
    "AWS_PROFILE",
    "AWS_REGION",
    "AWS_BEARER_TOKEN_BEDROCK",
    "AWS_WEB_IDENTITY_TOKEN_FILE",
    "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
)


@pytest.fixture(autouse=True)
def _isolate_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """Point XDG_DATA_HOME at a tmp dir and clear provider env keys."""
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    monkeypatch.delenv("OPENCODE_DB", raising=False)
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "config"))
    for _provider_id, _label, var in oc._ENV_PROVIDER_VARS:
        monkeypatch.delenv(var, raising=False)


def _write_auth(tmp_path: Path, providers: dict[str, object]) -> None:
    path = oc.opencode_auth_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(providers), encoding="utf-8")


def _write_config(tmp_path: Path, raw: str, filename: str = "opencode.json") -> None:
    path = tmp_path / "config" / "opencode" / filename
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(raw, encoding="utf-8")


def test_auth_path_honors_xdg_data_home(tmp_path: Path) -> None:
    assert oc.opencode_auth_path() == tmp_path / "share" / "opencode" / "auth.json"


def test_stored_providers_reads_auth_json_keys(tmp_path: Path) -> None:
    _write_auth(tmp_path, {"anthropic": {"type": "api", "key": "x"}, "openai": {"type": "oauth"}})
    assert set(oc._stored_providers()) == {"anthropic", "openai"}


def test_stored_providers_ignores_empty_entries(tmp_path: Path) -> None:
    """An empty provider object is config shape, not a usable stored credential."""
    _write_auth(
        tmp_path,
        {
            "anthropic": {"type": "api", "key": "x"},
            "openai": {},
            "groq": "",
        },
    )
    assert oc._stored_providers() == ("anthropic",)


def test_stored_providers_empty_when_missing_or_invalid(tmp_path: Path) -> None:
    assert oc._stored_providers() == ()  # no file
    oc.opencode_auth_path().parent.mkdir(parents=True, exist_ok=True)
    oc.opencode_auth_path().write_text("not json", encoding="utf-8")
    assert oc._stored_providers() == ()


def test_env_providers_detects_present_keys(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-y")
    labels = oc._env_providers()
    assert "OpenAI" in labels and "Anthropic" in labels


def test_summary_ready_without_a_provider_for_free_models(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """OpenCode's built-in free models need no sign-in, so an install alone is ready."""
    monkeypatch.setattr(oc, "harness_cli_installed", lambda _key: True)
    summary = oc.opencode_auth_summary()
    assert summary.ready is True
    assert summary.has_provider is False
    assert summary.describe() == "free models only (no provider signed in)"
    # An env key adds a provider on top.
    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    summary = oc.opencode_auth_summary()
    assert summary.ready is True
    assert summary.has_provider is True
    assert "env: OpenAI" in summary.describe()


def test_summary_not_ready_when_cli_absent(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(oc, "harness_cli_installed", lambda _key: False)
    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    assert oc.opencode_auth_summary().ready is False  # provider present but no binary


def test_describe_lists_stored_and_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(oc, "harness_cli_installed", lambda _key: True)
    _write_auth(tmp_path, {"anthropic": {"type": "api", "key": "x"}})
    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    text = oc.opencode_auth_summary().describe()
    assert "1 stored (anthropic)" in text
    assert "env: OpenAI" in text


def test_reachable_provider_ids_merges_stored_and_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    _write_auth(tmp_path, {"anthropic": {"type": "api", "key": "x"}})
    monkeypatch.setenv("OPENAI_API_KEY", "sk-x")
    ids = oc.reachable_provider_ids()
    assert "anthropic" in ids  # from auth.json
    assert "openai" in ids  # from env key
    assert "groq" not in ids


def test_reachable_provider_ids_always_include_free_provider(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """The ``opencode`` provider serves free models without any credential."""
    for _provider_id, _label, var in oc._ENV_PROVIDER_VARS:
        monkeypatch.delenv(var, raising=False)
    assert oc.reachable_provider_ids() == frozenset({"opencode"})


def test_stored_v2_credentials_map_to_legacy_entries(tmp_path: Path) -> None:
    write_credential_db(
        oc.opencode_data_dir(),
        [
            ("anthropic", {"type": "key", "key": "old"}, None, 1),
            ("anthropic", {"type": "key", "key": "new", "metadata": {"a": "b", "n": 1}}, 1, 0),
            (
                "openai",
                {
                    "type": "oauth",
                    "methodID": "chatgpt-browser",
                    "refresh": "r",
                    "access": "a",
                    "expires": 99,
                    "metadata": {"accountID": "acct"},
                },
                None,
                2,
            ),
            (None, {"type": "key", "key": "orphan"}, None, 3),
            ("broken", {"type": "mystery"}, None, 4),
        ],
    )
    assert oc.stored_v2_credentials() == {
        # The active row wins over a newer inactive one.
        "anthropic": {"type": "api", "key": "new", "metadata": {"a": "b"}},
        "openai": {
            "type": "oauth",
            "refresh": "r",
            "access": "a",
            "expires": 99,
            "accountId": "acct",
        },
    }


def test_user_opencode_api_keys_keep_v2_keys_convert_legacy_and_skip_oauth(
    tmp_path: Path,
) -> None:
    oauth = {"type": "oauth", "methodID": "device", "refresh": "r", "access": "a", "expires": 99}
    db_path = write_credential_db(
        oc.opencode_data_dir(),
        [
            # Equal activity: the newest key wins even when the older row comes last.
            ("anthropic", {"type": "key", "key": "fresh"}, 1, 2),
            ("anthropic", {"type": "key", "key": "older"}, 1, 1),
            ("github-copilot", oauth, None, 1),
            # A winning non-key row hides older keys and the auth.json key.
            ("openrouter", {"type": "key", "key": "old"}, None, 2),
            ("openrouter", oauth, 1, 0),
            ("azure", {"type": "key", "key": "old"}, None, 3),
            ("azure", {"type": "external", "methodID": "cli"}, 1, 0),
            ("broken", {"type": "key", "key": "old"}, None, 4),
            ("broken", {"type": "mystery"}, 1, 0),
            ("mistral", {"type": "key", "key": "m"}, None, 5),
            # Key form answers are kept; metadata has no place in connect/key.
            (
                "cloudflare-workers-ai",
                {
                    "type": "key",
                    "key": "c",
                    "configuration": {"accountId": "acct"},
                    "metadata": {"note": "n"},
                },
                None,
                6,
            ),
            # A key row with no string key is not usable and hides the integration.
            ("deepseek", {"type": "key", "key": "old"}, None, 7),
            ("deepseek", {"type": "key"}, 1, 0),
        ],
    )
    with sqlite3.connect(db_path) as conn:
        conn.execute("UPDATE credential SET label = '' WHERE integration_id = 'mistral'")
    _write_auth(
        tmp_path,
        {
            "anthropic": {"type": "api", "key": "stale"},
            "openrouter": {"type": "api", "key": "legacy"},
            "broken": {"type": "api", "key": "legacy"},
            "groq/": {"type": "api", "key": "g", "metadata": {"region": "eu"}},
            # wellknown needs a source registration that only OpenCode's import writes.
            "https://gateway.example/": {"type": "wellknown", "key": "k", "token": "t"},
            "openai": {"type": "oauth", "refresh": "r", "access": "a", "expires": 1},
        },
    )
    assert oc.user_opencode_api_keys() == {
        # v2 keys keep their stored key and label, and win over auth.json.
        "anthropic": oc.OpenCodeApiKey("x", "fresh"),
        "mistral": oc.OpenCodeApiKey("API key", "m"),
        "cloudflare-workers-ai": oc.OpenCodeApiKey("x", "c", {"accountId": "acct"}),
        # Legacy keys are used too, trailing slash stripped and metadata dropped.
        "groq": oc.OpenCodeApiKey("API key", "g"),
    }


_MALFORMED_CREDENTIAL_VALUES = {
    "invalid-json": "not json",
    "missing-type": "{}",
    "non-object": "[]",
    "non-string-type": '{"type": 1}',
}


@pytest.mark.parametrize(
    "failure",
    ["overflow", "invalid-timestamp", "incompatible-schema", *_MALFORMED_CREDENTIAL_VALUES],
)
def test_credential_history_requires_a_complete_snapshot(tmp_path: Path, failure: str) -> None:
    """An incomplete, unreadable, or unordered history cannot establish precedence."""
    _write_auth(tmp_path, {"anthropic": {"type": "api", "key": "legacy"}})
    row_count = oc._MAX_CREDENTIAL_ROWS if failure == "overflow" else 1
    active = 0 if failure in _MALFORMED_CREDENTIAL_VALUES else 1
    path = write_credential_db(
        oc.opencode_data_dir(),
        [("anthropic", {"type": "key", "key": "saved"}, active, 1)]
        + [(None, {}, None, 0)] * (row_count - 1),
    )
    assert oc.user_opencode_api_keys() == {"anthropic": oc.OpenCodeApiKey("x", "saved")}
    with sqlite3.connect(path) as conn:
        updated = "invalid" if failure == "invalid-timestamp" else 2
        oauth = json.dumps({"type": "oauth", "refresh": "r", "access": "a", "expires": 99})
        conn.execute(
            "INSERT INTO credential VALUES ('z', 'anthropic', 'x', ?, NULL, NULL, 1, 0, ?)",
            (_MALFORMED_CREDENTIAL_VALUES.get(failure, oauth), updated),
        )
        if failure == "incompatible-schema":
            conn.execute("ALTER TABLE credential RENAME COLUMN active TO enabled")
    # Neither the saved key nor the legacy key can safely override the newer row.
    assert oc.user_opencode_credentials() == oc.OpenCodeCredentials({}, {})
    assert oc.stored_v2_credentials() == {}
    assert oc.opencode_auth_summary().stored_providers == ()


def test_stored_v2_credentials_empty_without_db_or_table(tmp_path: Path) -> None:
    """A database without a credential table still permits legacy keys."""
    assert oc.stored_v2_credentials() == {}
    _write_auth(tmp_path, {"anthropic": {"type": "api", "key": "legacy"}})
    path = oc.opencode_data_dir() / "opencode.db"
    sqlite3.connect(path).close()  # a v1 DB without the credential table
    assert oc.stored_v2_credentials() == {}
    assert oc.user_opencode_api_keys() == {"anthropic": oc.OpenCodeApiKey("API key", "legacy")}


def test_host_imports_and_reads_no_stored_credentials_without_sqlite(tmp_path: Path) -> None:
    """The host daemon imports on a Python without ``_sqlite3``; stored credentials read empty."""
    database = tmp_path / "opencode.db"
    database.write_text("not a db", encoding="utf-8")
    script = textwrap.dedent(
        f"""
        import sys
        sys.modules["_sqlite3"] = None  # import _sqlite3 -> ImportError
        from pathlib import Path
        import omnigent.host.connect  # the host daemon's import path
        from omnigent.onboarding.opencode_auth import stored_v2_credentials
        assert stored_v2_credentials(Path({str(database)!r})) == {{}}
        print("ok")
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", script], capture_output=True, text=True, timeout=300, check=False
    )
    assert result.returncode == 0, result.stderr[-4000:]
    assert result.stdout.strip().endswith("ok")


def test_opencode_db_path_honors_opencode_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    assert oc.opencode_db_path() == tmp_path / "share" / "opencode" / "opencode.db"
    monkeypatch.setenv("OPENCODE_DB", "custom.db")
    assert oc.opencode_db_path() == tmp_path / "share" / "opencode" / "custom.db"
    monkeypatch.setenv("OPENCODE_DB", str(tmp_path / "abs.db"))
    assert oc.opencode_db_path() == tmp_path / "abs.db"
    monkeypatch.setenv("OPENCODE_DB", ":memory:")
    assert oc.opencode_db_path() is None


def test_summary_ready_on_free_models_with_empty_v2_db(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """An empty credential table has no provider but still runs the free models."""
    monkeypatch.setattr(oc, "harness_cli_installed", lambda _key: True)
    write_credential_db(oc.opencode_data_dir(), [])
    summary = oc.opencode_auth_summary()
    assert summary.stored_providers == ()
    assert summary.has_provider is False
    assert summary.ready is True


def test_summary_ready_with_only_v2_credentials(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """A v2-only login (SQLite, no auth.json) makes the harness ready."""
    monkeypatch.setattr(oc, "harness_cli_installed", lambda _key: True)
    write_credential_db(oc.opencode_data_dir(), [("anthropic", {"type": "key", "key": "k"}, 1, 0)])
    summary = oc.opencode_auth_summary()
    assert summary.stored_providers == ("anthropic",)
    assert summary.ready is True


@pytest.mark.parametrize("var", _AWS_BEDROCK_VARS)
def test_aws_credential_env_marks_bedrock_reachable(
    monkeypatch: pytest.MonkeyPatch, var: str
) -> None:
    """Any AWS variable OpenCode's Bedrock loader keys on counts as a provider."""
    monkeypatch.setattr(oc, "harness_cli_installed", lambda _key: True)
    monkeypatch.setenv(var, "placeholder")

    summary = oc.opencode_auth_summary()
    assert summary.ready is True
    assert summary.stored_providers == ()
    assert summary.env_providers == ("Amazon Bedrock",)
    assert "env: Amazon Bedrock" in summary.describe()
    assert oc.reachable_provider_ids() == frozenset({"opencode", "amazon-bedrock"})


@pytest.mark.parametrize(
    "var", ["AWS_SESSION_TOKEN", "AWS_DEFAULT_REGION", "AWS_SHARED_CREDENTIALS_FILE"]
)
def test_other_aws_env_does_not_mark_bedrock_reachable(
    monkeypatch: pytest.MonkeyPatch, var: str
) -> None:
    """AWS variables OpenCode's loader ignores must not read as a provider."""
    monkeypatch.setattr(oc, "harness_cli_installed", lambda _key: True)
    monkeypatch.setenv(var, "placeholder")

    assert oc.opencode_auth_summary().has_provider is False
    assert oc.reachable_provider_ids() == frozenset({"opencode"})


@pytest.mark.parametrize(
    ("filename", "raw"),
    [
        ("opencode.json", '{"provider": {"amazon-bedrock": {"options": {"profile": "work"}}}}'),
        (
            "opencode.json",
            '{"provider": {"amazon-bedrock": {"options": {"region": "us-west-2"}}}}',
        ),
        ("opencode.json", '{"provider": {"amazon-bedrock": {}}}'),
        (
            "opencode.json",
            '{"providers": {"amazon-bedrock": {"settings": {"region": "eu-west-1"}}}}',
        ),
        (
            "opencode.jsonc",
            "// AWS credentials come from the profile\n"
            '{"provider": {"amazon-bedrock": {"options": {"profile": "work",}}}}',
        ),
    ],
)
def test_bedrock_provider_block_is_ready_without_stored_auth_or_api_keys(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, filename: str, raw: str
) -> None:
    """OpenCode loads Bedrock from any ``amazon-bedrock`` provider block (v1 or v2 key)."""
    monkeypatch.setattr(oc, "harness_cli_installed", lambda _key: True)
    _write_config(tmp_path, raw, filename)

    summary = oc.opencode_auth_summary()
    assert summary.ready is True
    assert summary.stored_providers == ()
    assert summary.env_providers == ()
    assert summary.configured_providers == ("amazon-bedrock",)
    assert "config: amazon-bedrock" in summary.describe()
    assert oc.reachable_provider_ids() == frozenset({"opencode", "amazon-bedrock"})


@pytest.mark.parametrize(
    "raw",
    [
        "not json",
        "[]",
        '{"provider": []}',
        '{"provider": {"amazon-bedrock": "work"}}',
        '{"enabled_providers": ["amazon-bedrock"]}',
    ],
)
def test_config_without_bedrock_block_does_not_report_ready(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, raw: str
) -> None:
    """``enabled_providers`` only filters; a malformed file credits nothing."""
    monkeypatch.setattr(oc, "harness_cli_installed", lambda _key: True)
    _write_config(tmp_path, raw)

    assert oc.opencode_auth_summary().configured_providers == ()
    assert oc.reachable_provider_ids() == frozenset({"opencode"})

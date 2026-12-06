"""Tests for omnigent.onboarding.ambient — machine credential detection.

Detection reads the environment, two CLI-login files under ``$HOME``, a single
localhost TCP probe for Ollama, and — on macOS only — a ``claude auth status``
fallback for the Keychain-stored Claude credential. These tests redirect
``$HOME`` to a tmp dir, control the environment explicitly, and monkeypatch
both :func:`omnigent.onboarding.ambient._ollama_reachable` and
:func:`omnigent.onboarding.harness_install.harness_cli_logged_in` so no real
network or subprocess I/O occurs. Each test asserts the exact
:class:`DetectedProvider` fields (name / kind / family / source), not just the
count, so a wrong field turns the test red.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from omnigent.onboarding import ambient
from omnigent.onboarding.ambient import (
    DetectedProvider,
    detect_providers,
)

# Every provider env var ambient may read — cleared in the base fixture so
# the host's own keys don't leak into the deterministic detection tests.
_PROVIDER_ENV_VARS = [
    "ANTHROPIC_API_KEY",
    "OMNIGENT_ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "OMNIGENT_OPENAI_API_KEY",
    "OPENAI_BASE_URL",
    "OMNIGENT_OPENAI_BASE_URL",
    "OPENROUTER_API_KEY",
    "OMNIGENT_OPENROUTER_API_KEY",
    "GEMINI_API_KEY",
    "OMNIGENT_GEMINI_API_KEY",
    "CLAUDE_CODE_USE_VERTEX",
    "ANTHROPIC_VERTEX_PROJECT_ID",
    "CLOUD_ML_REGION",
]


@pytest.fixture
def clean_env(tmp_path, monkeypatch: pytest.MonkeyPatch):
    """Isolate detection: empty HOME, no provider keys, Ollama unreachable.

    Redirects ``$HOME`` to a tmp dir (so the CLI-login path checks see no
    credential files), clears every provider env var, stubs
    ``_ollama_reachable`` to ``False``, and stubs the macOS Keychain fallback
    (``harness_cli_logged_in``) to ``False`` so the suite never shells out to a
    real ``claude auth status`` — keeping detection deterministic and free of
    real I/O even when the suite runs on a macOS host with a logged-in CLI.
    Individual tests then opt back in to exactly the signal they exercise.

    :param tmp_path: pytest's per-test temporary directory fixture.
    :param monkeypatch: pytest's env/attr patching fixture.
    :returns: The tmp HOME path, e.g. ``"/tmp/pytest-.../test_x0"``.
    """
    from omnigent.onboarding import harness_install

    monkeypatch.setenv("HOME", str(tmp_path))
    for var in _PROVIDER_ENV_VARS:
        monkeypatch.delenv(var, raising=False)
    monkeypatch.setattr(ambient, "_ollama_reachable", lambda: False)
    # Neutralize the macOS Keychain fallback by default (the file check already
    # sees no creds under the tmp HOME). The detected/absent tests override this.
    monkeypatch.setattr(harness_install, "harness_cli_logged_in", lambda key: False)
    return tmp_path


@pytest.mark.parametrize(
    "configured",
    [
        pytest.param(
            "alias",
            marks=pytest.mark.skipif(
                os.name == "nt", reason="directory symlinks require POSIX test support"
            ),
        ),
        pytest.param(None, id="unset"),
        pytest.param("", id="empty"),
    ],
)
def test_claude_user_settings_sources_include_alias_and_target(
    clean_env: Path, monkeypatch: pytest.MonkeyPatch, configured: str | None
) -> None:
    workspace = clean_env / "workspace"
    workspace.mkdir()
    config = clean_env / ("parent-config" if configured == "alias" else ".claude")
    config.mkdir()
    (config / "settings.json").write_text('{"env":{"ANTHROPIC_AUTH_TOKEN":"parent-only"}}')
    selected = workspace / "alias" if configured == "alias" else config
    if configured == "alias":
        selected.symlink_to(config, target_is_directory=True)
    (workspace / "settings.json").write_text('{"env":{"ANTHROPIC_AUTH_TOKEN":"cwd-only"}}')
    if configured is None:
        monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    else:
        monkeypatch.setenv("CLAUDE_CONFIG_DIR", configured)

    settings, sources = ambient.read_claude_user_settings_with_sources(str(workspace))

    assert settings == {"env": {"ANTHROPIC_AUTH_TOKEN": "parent-only"}}
    assert set(sources) == {
        selected,
        selected / "settings.json",
        config,
        config / "settings.json",
    }


def test_no_credentials_detected(clean_env) -> None:
    """With nothing present, detection returns an empty list.

    Failure means a stray host credential leaked into the test, or
    detection fabricated a provider with no backing signal.
    """
    assert detect_providers() == []


@pytest.mark.parametrize(
    "env_var,expected",
    [
        (
            "ANTHROPIC_API_KEY",
            DetectedProvider(
                name="anthropic", kind="key", family="anthropic", source="$ANTHROPIC_API_KEY"
            ),
        ),
        (
            "OPENAI_API_KEY",
            DetectedProvider(name="openai", kind="key", family="openai", source="$OPENAI_API_KEY"),
        ),
        (
            "OPENROUTER_API_KEY",
            DetectedProvider(
                name="openrouter", kind="key", family="openai", source="$OPENROUTER_API_KEY"
            ),
        ),
        (
            "GEMINI_API_KEY",
            # Gemini serves the ``gemini`` surface (the antigravity-sdk harness
            # drives the Gemini SDK with a GEMINI_API_KEY), so a detected key
            # is mapped to the gemini family — no longer dropped as family None.
            DetectedProvider(name="gemini", kind="key", family="gemini", source="$GEMINI_API_KEY"),
        ),
    ],
)
def test_env_key_detection(
    clean_env, monkeypatch: pytest.MonkeyPatch, env_var: str, expected: DetectedProvider
) -> None:
    """Each provider env key is detected with the right family mapping.

    Failure means a key would be missed, or mapped to the wrong family —
    routing a Claude key through the OpenAI surface, say.
    """
    monkeypatch.setenv(env_var, "some-secret-value")
    detected = detect_providers()
    # Exactly the one key we set is detected, with all fields exact.
    assert detected == [expected]


def test_env_key_detection_accepts_omnigent_prefixed_alias(
    clean_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """An ``OMNIGENT_``-prefixed key is detected without setting the raw name."""
    monkeypatch.setenv("OMNIGENT_ANTHROPIC_API_KEY", "some-secret-value")

    detected = detect_providers()

    assert detected == [
        DetectedProvider(
            name="anthropic",
            kind="key",
            family="anthropic",
            source="$OMNIGENT_ANTHROPIC_API_KEY",
        )
    ]


def test_empty_env_key_not_detected(clean_env, monkeypatch: pytest.MonkeyPatch) -> None:
    """An empty (set-but-blank) env var is not treated as a credential.

    Failure means a ``ANTHROPIC_API_KEY=""`` would surface a bogus
    detection that resolves to an empty bearer token downstream.
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", "")
    assert detect_providers() == []


@pytest.mark.parametrize(
    "creds_json",
    [
        # Renewable login: refresh token present (access token may be stale).
        '{"claudeAiOauth": {"accessToken": "at-real", "refreshToken": "rt-real", "expiresAt": 1}}',
        # No refresh token, but the access token is far from expiry.
        '{"claudeAiOauth": {"accessToken": "at-real", "refreshToken": "", '
        '"expiresAt": 99999999999999}}',
    ],
)
def test_claude_cli_login_detected(clean_env, creds_json: str) -> None:
    """A ``~/.claude/.credentials.json`` carrying a usable login is detected.

    Failure means a genuinely logged-in Claude CLI would not be offered during
    setup. The two shapes cover the "renewable (refresh token)" and "unexpired
    access token" branches of usability.
    """
    cred_dir = clean_env / ".claude"
    cred_dir.mkdir()
    (cred_dir / ".credentials.json").write_text(creds_json, encoding="utf-8")
    detected = detect_providers()
    assert detected == [
        DetectedProvider(
            name="claude",
            kind="subscription",
            family="anthropic",
            source="claude CLI login",
        )
    ]


@pytest.mark.parametrize(
    "creds_json",
    [
        "{}",  # empty — logged out / never logged in
        '{"claudeAiOauth": {}}',  # present object, no tokens
        '{"claudeAiOauth": {"accessToken": "", "refreshToken": "rt"}}',  # blank access token
        # Expired access token with NO refresh token → dead (re-login needed).
        '{"claudeAiOauth": {"accessToken": "at", "refreshToken": "", "expiresAt": 1}}',
        '{"claudeAiOauth": null}',
        "not json",  # malformed
    ],
)
def test_claude_auth_without_credential_not_detected(clean_env, creds_json: str) -> None:
    """A ``.credentials.json`` with no usable login is NOT detected (claude Fix 1).

    Mirrors the codex check: existence alone used to count as a subscription, so
    an empty / logged-out / expired-without-refresh / malformed file planted a
    phantom claude subscription. The expired-without-refresh case is the
    important one — an expired access token with a refresh token is still usable
    (covered above), but with neither it's a dead login. Failure means the
    over-detection regressed.
    """
    cred_dir = clean_env / ".claude"
    cred_dir.mkdir()
    (cred_dir / ".credentials.json").write_text(creds_json, encoding="utf-8")
    assert detect_providers() == []


@pytest.mark.parametrize(
    "auth_json",
    [
        # apikey mode: a baked-in OpenAI API key.
        '{"auth_mode": "apikey", "OPENAI_API_KEY": "sk-codex-real"}',
        # chatgpt mode: an OAuth access token.
        '{"auth_mode": "chatgpt", "tokens": {"access_token": "at-real", '
        '"refresh_token": "", "id_token": ""}}',
        # chatgpt mode: only a refresh token (CLI mints a fresh access token).
        '{"tokens": {"access_token": "", "refresh_token": "rt-real", "id_token": ""}}',
        # enterprise / external-token integration.
        '{"personal_access_token": "pat-real"}',
    ],
)
def test_codex_cli_login_detected(clean_env, auth_json: str) -> None:
    """A ``~/.codex/auth.json`` carrying a credential is detected as a subscription.

    Failure means a genuinely logged-in Codex CLI would not be offered during
    setup, forcing the user to paste a key they don't need. Each parametrization
    is a distinct usable ``AuthDotJson`` shape (apikey, chatgpt access token,
    refresh-token-only, enterprise PAT).
    """
    cred_dir = clean_env / ".codex"
    cred_dir.mkdir()
    (cred_dir / "auth.json").write_text(auth_json, encoding="utf-8")
    detected = detect_providers()
    assert detected == [
        DetectedProvider(
            name="codex",
            kind="subscription",
            family="openai",
            source="codex CLI login",
        )
    ]


@pytest.mark.parametrize(
    "auth_json",
    [
        "{}",  # empty object — logged out / never logged in
        '{"auth_mode": "apikey", "OPENAI_API_KEY": ""}',  # blank key
        '{"auth_mode": "apikey", "OPENAI_API_KEY": null}',  # null key
        '{"tokens": {"access_token": "", "refresh_token": "", "id_token": ""}}',  # empty tokens
        '{"tokens": null}',  # null tokens
        "not json at all",  # malformed
        "[1, 2, 3]",  # valid JSON but not an object
    ],
)
def test_codex_auth_without_credential_not_detected(clean_env, auth_json: str) -> None:
    """A ``~/.codex/auth.json`` that carries no usable credential is NOT detected.

    This is the core fix: existence alone used to count as a subscription, so an
    empty / logged-out / malformed file planted a phantom ``codex`` subscription
    provider. That phantom could claim the openai-family default and shadow a
    real configured credential, dropping Codex to its own login screen. Failure
    here means the over-detection regressed and the phantom subscription is back.
    """
    cred_dir = clean_env / ".codex"
    cred_dir.mkdir()
    (cred_dir / "auth.json").write_text(auth_json, encoding="utf-8")
    # No codex detection at all — empty list (nothing else is configured).
    assert detect_providers() == []


@pytest.mark.parametrize(
    ("auth_json", "expected_mode"),
    [
        # apikey mode: only a baked-in OpenAI API key.
        ('{"auth_mode": "apikey", "OPENAI_API_KEY": "sk-codex-real"}', "apikey"),
        # chatgpt mode: OAuth tokens.
        (
            '{"auth_mode": "chatgpt", "tokens": {"access_token": "at-real", '
            '"refresh_token": "", "id_token": ""}}',
            "chatgpt",
        ),
        # refresh-token-only still authenticates as the ChatGPT plan.
        ('{"tokens": {"access_token": "", "refresh_token": "rt-real"}}', "chatgpt"),
        # tokens win over a co-present API key (mirrors codex's own resolution).
        (
            '{"OPENAI_API_KEY": "sk-x", "tokens": {"access_token": "at-real"}}',
            "chatgpt",
        ),
        # enterprise / external-token integration.
        ('{"personal_access_token": "pat-real"}', "pat"),
        # no usable credential at all.
        ("{}", None),
        ('{"OPENAI_API_KEY": ""}', None),
        ("not json at all", None),
    ],
)
def test_codex_auth_effective_mode(clean_env, auth_json: str, expected_mode: str | None) -> None:
    """``codex_auth_effective_mode`` names the credential the login really uses.

    This is what lets the provider listing say "API key login" instead of a
    bare "subscription" — a drift that sent quota diagnoses at the wrong
    credential. Failure means the mode discriminator no longer mirrors the
    codex CLI's own ``auth_mode`` resolution.
    """
    cred_dir = clean_env / ".codex"
    cred_dir.mkdir()
    auth_path = cred_dir / "auth.json"
    auth_path.write_text(auth_json, encoding="utf-8")
    assert ambient.codex_auth_effective_mode(auth_path) == expected_mode


def test_codex_auth_effective_mode_missing_file(clean_env) -> None:
    """A missing ``auth.json`` yields no mode (no login to describe)."""
    assert ambient.codex_auth_effective_mode(clean_env / ".codex" / "auth.json") is None


def test_claude_macos_keychain_login_detected(clean_env, monkeypatch: pytest.MonkeyPatch) -> None:
    """On macOS with no creds file, a Keychain login (CLI status) is detected.

    The bug this fixes: Claude Code stores its OAuth in the macOS Keychain, not
    ``~/.claude/.credentials.json``, so the file check misses a real, working
    subscription — and ``configure harnesses`` failed to auto-detect it even
    though the same machine could sign in without a web login. With the file
    absent, detection must fall back to the CLI status check on macOS. Failure
    means the Keychain subscription is silently dropped again.
    """
    monkeypatch.setattr(ambient.sys, "platform", "darwin")
    # No ~/.claude/.credentials.json under the tmp HOME → file check is False,
    # forcing the macOS Keychain fallback. The fallback asks the CLI (which
    # reads the Keychain); stub it so no real ``claude auth status`` runs.
    from omnigent.onboarding import harness_install

    seen_keys: list[str] = []

    def _fake_logged_in(key: str) -> bool:
        seen_keys.append(key)
        return True

    monkeypatch.setattr(harness_install, "harness_cli_logged_in", _fake_logged_in)
    detected = detect_providers()
    # The fallback queried the CLI for the anthropic family specifically.
    assert seen_keys == ["anthropic"]
    assert detected == [
        DetectedProvider(
            name="claude",
            kind="subscription",
            family="anthropic",
            source="claude CLI login",
        )
    ]


def test_claude_macos_keychain_absent_not_detected(
    clean_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On macOS with no creds file and a logged-out CLI, claude is NOT detected.

    The Keychain fallback runs (file is absent) but the CLI reports no login, so
    detection must stay empty — no phantom subscription. Failure means the macOS
    fallback fabricates a subscription whenever the file happens to be missing.
    """
    monkeypatch.setattr(ambient.sys, "platform", "darwin")
    from omnigent.onboarding import harness_install

    seen_keys: list[str] = []

    def _fake_logged_in(key: str) -> bool:
        seen_keys.append(key)
        return False

    monkeypatch.setattr(harness_install, "harness_cli_logged_in", _fake_logged_in)
    # The fallback was consulted (proving it ran) but reported no login.
    assert detect_providers() == []
    assert seen_keys == ["anthropic"]


def test_claude_linux_no_keychain_cli_fallback(clean_env, monkeypatch: pytest.MonkeyPatch) -> None:
    """On Linux the CLI-status fallback never runs — detection stays file-only.

    The macOS Keychain fallback is gated on ``sys.platform == "darwin"``: Linux
    stores the credential in the file, so a subprocess fallback would be both
    wrong (Linux is file-accurate) and a needless cost. The stub raises if
    called, so any Linux invocation of the CLI fallback fails the test.
    """
    monkeypatch.setattr(ambient.sys, "platform", "linux")
    from omnigent.onboarding import harness_install

    def _must_not_call(key: str) -> bool:
        raise AssertionError(f"CLI fallback must not run on Linux (key={key!r})")

    monkeypatch.setattr(harness_install, "harness_cli_logged_in", _must_not_call)
    # No creds file under tmp HOME, and the fallback is gated off → empty.
    assert detect_providers() == []


def test_claude_macos_file_present_skips_cli_fallback(
    clean_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """On macOS a usable creds file is detected without invoking the CLI.

    Detection is file-first: when ``~/.claude/.credentials.json`` already
    carries a usable login, the macOS path must short-circuit and never pay the
    ``claude auth status`` subprocess. The stub raises if called, so a redundant
    fallback fails the test.
    """
    monkeypatch.setattr(ambient.sys, "platform", "darwin")
    from omnigent.onboarding import harness_install

    def _must_not_call(key: str) -> bool:
        raise AssertionError(f"file-present path must not invoke the CLI (key={key!r})")

    monkeypatch.setattr(harness_install, "harness_cli_logged_in", _must_not_call)
    cred_dir = clean_env / ".claude"
    cred_dir.mkdir()
    (cred_dir / ".credentials.json").write_text(
        '{"claudeAiOauth": {"accessToken": "at-real", "refreshToken": "rt-real"}}',
        encoding="utf-8",
    )
    detected = detect_providers()
    assert detected == [
        DetectedProvider(
            name="claude",
            kind="subscription",
            family="anthropic",
            source="claude CLI login",
        )
    ]


def test_ollama_detected_when_reachable(clean_env, monkeypatch: pytest.MonkeyPatch) -> None:
    """A reachable local Ollama is detected as a local openai provider.

    Uses the monkeypatched ``_ollama_reachable`` so no real socket is
    opened. Failure means a running local model server would not be offered.
    """
    monkeypatch.setattr(ambient, "_ollama_reachable", lambda: True)
    detected = detect_providers()
    assert detected == [
        DetectedProvider(
            name="ollama",
            kind="local",
            family="openai",
            source="http://localhost:11434",
        )
    ]


def test_detection_priority_order(clean_env, monkeypatch: pytest.MonkeyPatch) -> None:
    """All signals together are returned in env → claude → codex → ollama order.

    Failure means the stable ordering broke, so the setup UI would present
    detected providers in a non-deterministic / surprising order.
    """
    monkeypatch.setenv("ANTHROPIC_API_KEY", "k-ant")
    monkeypatch.setenv("OPENAI_API_KEY", "k-oai")
    claude_dir = clean_env / ".claude"
    claude_dir.mkdir()
    # A real credential — existence alone is no longer enough to be detected.
    (claude_dir / ".credentials.json").write_text(
        '{"claudeAiOauth": {"accessToken": "at-real", "refreshToken": "rt-real"}}',
        encoding="utf-8",
    )
    codex_dir = clean_env / ".codex"
    codex_dir.mkdir()
    # A real credential — existence alone is no longer enough to be detected.
    (codex_dir / "auth.json").write_text(
        '{"auth_mode": "apikey", "OPENAI_API_KEY": "sk-codex-real"}', encoding="utf-8"
    )
    monkeypatch.setattr(ambient, "_ollama_reachable", lambda: True)

    detected = detect_providers()
    # Env keys first, in PROVIDER_ENV_VARS iteration order (openai precedes
    # anthropic in that dict), then claude login, codex login, ollama.
    assert [d.name for d in detected] == ["openai", "anthropic", "claude", "codex", "ollama"]


# ── Codex config.toml custom provider (cli-config) detection ───────────────

# The shape a Codex setup writes (Unity Gateway mode): a custom
# [model_providers.Databricks] table authenticated by a token-printing
# command, selected via a top-level model_provider — and NO auth.json.
_ISAAC_STYLE_CODEX_CONFIG = """
model_provider = "Databricks"

[model_providers.Databricks]
name = "Databricks Unity Gateway"
base_url = "https://example.ai-gateway.cloud.databricks.com/codex/v1"
wire_api = "responses"

[model_providers.Databricks.auth]
command = "jq"
args = ["-r", ".access_token", "/home/user/.databricks/model-serving-token.json"]
timeout_ms = 5000
refresh_interval_ms = 1500000

[profiles.default]
model_provider = "Databricks"
"""

# The DetectedProvider the isaac-style config must produce, asserted by
# full equality so any drifted field (name slug, kind, family, source
# wording, provider id, display name) turns the test red.
_ISAAC_STYLE_DETECTION = DetectedProvider(
    name="codex-databricks",
    kind="cli-config",
    family="openai",
    source="~/.codex/config.toml provider 'Databricks'",
    model_provider="Databricks",
    display_name="Databricks Unity Gateway",
)


def _write_codex_config(home, body: str) -> None:
    """Write a ``~/.codex/config.toml`` under the test HOME.

    :param home: The tmp HOME directory (from the ``clean_env`` fixture).
    :param body: The TOML text to write, e.g.
        :data:`_ISAAC_STYLE_CODEX_CONFIG`.
    """
    codex_dir = home / ".codex"
    codex_dir.mkdir(exist_ok=True)
    (codex_dir / "config.toml").write_text(body)


def test_codex_config_custom_provider_detected(clean_env) -> None:
    """An isaac-style config.toml (custom provider + auth command) is detected.

    This is the state a Codex setup leaves behind — no
    auth.json at all — which the subscription detection cannot see. Failure
    means managed users' gateway-configured codex shows as "not configured"
    in setup (the original bug).
    """
    _write_codex_config(clean_env, _ISAAC_STYLE_CODEX_CONFIG)
    assert detect_providers() == [_ISAAC_STYLE_DETECTION]


@pytest.mark.parametrize(
    ("settings", "refresh_interval", "timeout"),
    [
        ("timeout_ms = 5000\nrefresh_interval_ms = 1500000", 1_500_000, 5_000),
        ("", 0, 20_000),
        ("timeout_ms = 0\nrefresh_interval_ms = -1", 0, 20_000),
        ('timeout_ms = "slow"\nrefresh_interval_ms = "often"', 0, 20_000),
        ("timeout_ms = true\nrefresh_interval_ms = true", 0, 20_000),
    ],
)
def test_codex_config_provider_transport_reads_base_url_and_auth(
    clean_env, settings: str, refresh_interval: int, timeout: int
) -> None:
    """``codex_config_provider_transport`` returns base_url + a shell auth command.

    The runtime-routing counterpart of the detection: pi-native reads this to
    point Pi at the user's Databricks gateway. The ``[X.auth]`` command + args
    are rebuilt into a single shell-safe string.
    """
    from omnigent.onboarding.ambient import (
        _codex_config_path,
        codex_config_provider_transport,
        codex_config_uses_databricks_gateway,
    )

    _write_codex_config(
        clean_env,
        _ISAAC_STYLE_CODEX_CONFIG.replace(
            "timeout_ms = 5000\nrefresh_interval_ms = 1500000", settings
        ),
    )
    transport = codex_config_provider_transport(_codex_config_path(), "Databricks")
    assert transport is not None
    assert transport.base_url == "https://example.ai-gateway.cloud.databricks.com/codex/v1"
    assert transport.auth_command == (
        "jq -r .access_token /home/user/.databricks/model-serving-token.json"
    )
    assert transport.auth_refresh_interval_ms == refresh_interval
    assert transport.auth_timeout_ms == timeout

    config_path = _codex_config_path()
    assert codex_config_uses_databricks_gateway(config_path, "Databricks")
    config_path.write_text(
        config_path.read_text().replace("model_providers.Databricks", "model_providers.openai")
    )
    assert not codex_config_uses_databricks_gateway(config_path, "openai")


@pytest.mark.parametrize(
    "endpoint",
    [
        pytest.param("https://gateway.example.com/codex/v1", id="unrelated-endpoint"),
        pytest.param("https://workspace.ai-gateway.example.test/anthropic", id="wrong-surface"),
        pytest.param("http://workspace.ai-gateway.example.test/codex/v1", id="http"),
        pytest.param("https://[invalid/codex/v1", id="malformed-url"),
    ],
)
def test_codex_config_rejects_incompatible_gateway(
    clean_env: Path, endpoint: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.DATABRICKS_TRUSTED_HOST_SUFFIXES", (".example.test",)
    )
    _write_codex_config(
        clean_env,
        f'[model_providers.Databricks]\nbase_url = "{endpoint}"\n',
    )
    assert not ambient.codex_config_uses_databricks_gateway(
        ambient._codex_config_path(), "Databricks"
    )


def test_codex_config_provider_transport_missing_table_returns_none(clean_env) -> None:
    """An absent / unnamed ``[model_providers.X]`` table → ``None``."""
    from omnigent.onboarding.ambient import (
        _codex_config_path,
        codex_config_provider_transport,
    )

    _write_codex_config(clean_env, 'model_provider = "Databricks"\n')
    assert codex_config_provider_transport(_codex_config_path(), "Databricks") is None
    # Missing file is also graceful.
    assert codex_config_provider_transport(clean_env / "nope.toml", "Databricks") is None


def test_codex_config_detected_before_codex_login(clean_env) -> None:
    """With BOTH a custom config provider and a codex login, config wins priority.

    Detection order drives the auto-default in the read-time merge, and
    plain ``codex`` on such a machine uses config.toml's default provider
    (it beats auth.json) — omnigents must match. Failure means the
    subscription would auto-default and route differently from the user's
    own ``codex`` terminal.
    """
    _write_codex_config(clean_env, _ISAAC_STYLE_CODEX_CONFIG)
    codex_dir = clean_env / ".codex"
    (codex_dir / "auth.json").write_text('{"OPENAI_API_KEY": "sk-test"}')

    detected = detect_providers()
    # Exactly the two codex signals, config provider first (priority order).
    assert [(d.name, d.kind) for d in detected] == [
        ("codex-databricks", "cli-config"),
        ("codex", "subscription"),
    ]


def test_codex_config_active_profile_overrides_top_level(clean_env) -> None:
    """A top-level ``profile`` selection beats the top-level ``model_provider``.

    Mirrors codex's own resolution (the active profile's model_provider wins
    after profile merge). Failure means detection adopts the wrong provider
    on a profile-switched config.
    """
    _write_codex_config(
        clean_env,
        """
profile = "work"
model_provider = "TopLevel"

[model_providers.TopLevel]
name = "Top Level"
base_url = "https://top.example/v1"
[model_providers.TopLevel.auth]
command = "top-token"

[profiles.work]
model_provider = "WorkProvider"

[model_providers.WorkProvider]
name = "Work Provider"
base_url = "https://work.example/v1"
[model_providers.WorkProvider.auth]
command = "work-token"
""",
    )
    detected = detect_providers()
    # The active profile's provider, not the top-level one — wrong id here
    # means the profile merge is ignored.
    assert [d.model_provider for d in detected] == ["WorkProvider"]
    assert detected[0].display_name == "Work Provider"


def test_codex_config_display_name_falls_back_to_provider_id(clean_env) -> None:
    """A provider table without a ``name`` field labels as its id.

    Failure (None / empty display name) would render a blank label in the
    configure-harnesses listing.
    """
    _write_codex_config(
        clean_env,
        """
model_provider = "MyProxy"
[model_providers.MyProxy]
base_url = "https://proxy.example/v1"
[model_providers.MyProxy.auth]
command = "print-token"
""",
    )
    detected = detect_providers()
    assert [d.display_name for d in detected] == ["MyProxy"]


@pytest.mark.parametrize(
    "label,body",
    [
        # The default provider is codex's built-in "openai" — that's the
        # subscription / API-key path, not a config-defined credential.
        (
            "builtin-provider",
            'model_provider = "openai"\n'
            '[model_providers.Custom]\n[model_providers.Custom.auth]\ncommand = "x"\n',
        ),
        # No model_provider at all → codex defaults to builtin "openai".
        (
            "no-model-provider",
            '[model_providers.Custom]\n[model_providers.Custom.auth]\ncommand = "x"\n',
        ),
        # Selected provider has no [model_providers.X] table → codex itself
        # would fail; nothing usable to adopt.
        ("missing-table", 'model_provider = "Ghost"\n'),
        # requires_openai_auth rides the ChatGPT login — auth.json territory.
        (
            "requires-openai-auth",
            'model_provider = "Custom"\n'
            "[model_providers.Custom]\n"
            "requires_openai_auth = true\n"
            '[model_providers.Custom.auth]\ncommand = "x"\n',
        ),
        # env_key-based auth is deliberately excluded: the codex executor's
        # scrubbed subprocess env would not carry the var, so adopting it
        # would 401 at run time despite detecting as configured.
        (
            "env-key-only",
            'model_provider = "Custom"\n[model_providers.Custom]\nenv_key = "CUSTOM_API_KEY"\n',
        ),
        # An auth table without a command carries no usable credential.
        (
            "auth-without-command",
            'model_provider = "Custom"\n'
            "[model_providers.Custom]\n"
            "[model_providers.Custom.auth]\n"
            "timeout_ms = 5000\n",
        ),
        # Malformed TOML must degrade to "not configured", not crash setup.
        ("malformed-toml", "model_provider = [unclosed\n"),
    ],
)
def test_codex_config_not_detected(clean_env, label: str, body: str) -> None:
    """Configs without a usable custom default provider detect nothing.

    Failure means detection adopts a provider codex itself could not
    authenticate with (or crashes on a malformed file).
    """
    _write_codex_config(clean_env, body)
    assert detect_providers() == []


@pytest.mark.parametrize(
    "label,auth_lines",
    [
        # Inline static bearer token.
        ("bearer-token", 'experimental_bearer_token = "tok-123"'),
        # AWS SigV4 request signing (Bedrock-style).
        ("aws-sigv4", '[model_providers.Custom.aws]\nregion = "us-east-1"'),
        # A static Authorization header.
        (
            "authorization-header",
            '[model_providers.Custom.http_headers]\nAuthorization = "Bearer tok"',
        ),
        # Azure-style API key header.
        (
            "api-key-header",
            '[model_providers.Custom.http_headers]\napi-key = "ak-test"',
        ),
    ],
)
def test_codex_config_other_self_contained_auth_detected(
    clean_env, label: str, auth_lines: str
) -> None:
    """Every self-contained auth shape codex supports counts as configured.

    Failure means a provider codex can authenticate with (bearer / SigV4 /
    static auth header) is invisible to setup.
    """
    _write_codex_config(
        clean_env,
        f'model_provider = "Custom"\n[model_providers.Custom]\n{auth_lines}\n',
    )
    detected = detect_providers()
    assert [d.model_provider for d in detected] == ["Custom"]


# ── Claude on Vertex AI (GCP ADC) detection ──────────────────────────────────


def test_vertex_claude_detected_with_all_env_vars(
    clean_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """All three Vertex env vars present → vertex-claude is detected.

    Claude Code natively supports Vertex AI via CLAUDE_CODE_USE_VERTEX,
    ANTHROPIC_VERTEX_PROJECT_ID, and CLOUD_ML_REGION. When all three are
    set, ambient detection must surface a vertex-claude provider so
    Omnigent recognises the credential and routes through the CLI's own
    Vertex auth (GCP ADC).
    """
    monkeypatch.setenv("CLAUDE_CODE_USE_VERTEX", "1")
    monkeypatch.setenv("ANTHROPIC_VERTEX_PROJECT_ID", "my-gcp-project")
    monkeypatch.setenv("CLOUD_ML_REGION", "us-east5")
    detected = detect_providers()
    assert detected == [
        DetectedProvider(
            name="vertex-claude",
            kind="key",
            family="anthropic",
            source="$CLAUDE_CODE_USE_VERTEX",
        )
    ]


@pytest.mark.parametrize(
    "label,env",
    [
        ("missing-use-vertex", {"ANTHROPIC_VERTEX_PROJECT_ID": "p", "CLOUD_ML_REGION": "r"}),
        ("missing-project-id", {"CLAUDE_CODE_USE_VERTEX": "1", "CLOUD_ML_REGION": "r"}),
        ("missing-region", {"CLAUDE_CODE_USE_VERTEX": "1", "ANTHROPIC_VERTEX_PROJECT_ID": "p"}),
        (
            "use-vertex-false",
            {
                "CLAUDE_CODE_USE_VERTEX": "0",
                "ANTHROPIC_VERTEX_PROJECT_ID": "p",
                "CLOUD_ML_REGION": "r",
            },
        ),
        (
            "use-vertex-blank",
            {
                "CLAUDE_CODE_USE_VERTEX": "",
                "ANTHROPIC_VERTEX_PROJECT_ID": "p",
                "CLOUD_ML_REGION": "r",
            },
        ),
    ],
)
def test_vertex_claude_not_detected_when_incomplete(
    clean_env, monkeypatch: pytest.MonkeyPatch, label: str, env: dict[str, str]
) -> None:
    """Missing or disabled Vertex env vars → no vertex-claude detection.

    All three vars must be present and CLAUDE_CODE_USE_VERTEX must be
    truthy. Failure means a partial configuration would surface a bogus
    provider that fails at run time.
    """
    for var, val in env.items():
        monkeypatch.setenv(var, val)
    assert detect_providers() == []


def test_prewarm_detect_providers_is_consumed_once(
    clean_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A prewarmed sweep serves exactly the next detection, then expires.

    One-shot semantics keep staleness bounded: only the runner-boot consumer
    (seconds after the prewarm) sees the snapshot; every later call runs a
    fresh sweep, exactly as before the prewarm existed.
    """
    sweeps: list[str] = []
    sentinel = [
        DetectedProvider(name="claude", kind="subscription", family="anthropic", source="test")
    ]

    def _fake_sweep() -> list[DetectedProvider]:
        sweeps.append("sweep")
        return sentinel

    monkeypatch.setattr(ambient, "_detect_providers_now", _fake_sweep)
    monkeypatch.setattr(ambient, "_prewarmed_detection", None)

    ambient.prewarm_detect_providers()
    # Consumes the prewarmed future — no second sweep.
    assert detect_providers() == sentinel
    assert sweeps == ["sweep"]
    # The next call is fresh, not the stale snapshot.
    assert detect_providers() == sentinel
    assert sweeps == ["sweep", "sweep"]


def test_prewarm_detect_providers_failure_falls_back_to_fresh_sweep(
    clean_env, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A crashed speculative sweep must not poison the real detection."""
    sweeps: list[str] = []

    def _flaky_sweep() -> list[DetectedProvider]:
        sweeps.append("sweep")
        if len(sweeps) == 1:
            raise RuntimeError("scripted prewarm failure")
        return []

    monkeypatch.setattr(ambient, "_detect_providers_now", _flaky_sweep)
    monkeypatch.setattr(ambient, "_prewarmed_detection", None)

    ambient.prewarm_detect_providers()
    assert detect_providers() == []
    assert sweeps == ["sweep", "sweep"]


# --- Claude Code managed-settings gateway (the shape a Claude setup writes) ---
#
# The credential lives in Claude Code's own enterprise settings, so omnigent
# REFLECTS it (readiness + label) but surfaces it as the existing `subscription`
# credential — never a new `cli-config` provider shape, which released/stale
# runners reject at parse (the version-skew break that got the first attempt
# reverted). These tests pin that: detection yields a subscription, and the
# managed paths are read from an explicit tuple (absolute paths escape $HOME).

_ISAAC_CLAUDE_SETTINGS: dict[str, object] = {
    "env": {
        "ANTHROPIC_BASE_URL": "https://dbc-test.cloud.databricks.com/ai-gateway/anthropic",
        "ANTHROPIC_DEFAULT_OPUS_MODEL": "system.ai.claude-opus-4-8",
    },
    "apiKeyHelper": "jq -r '.access_token' ~/.databricks/model-serving-token.json",
}


def _write_managed_settings(home, monkeypatch, payload: object):
    """Write a Claude Code managed-settings file and point detection at it."""
    import json

    path = home / "managed-settings.json"
    path.write_text(json.dumps(payload))
    monkeypatch.setattr(ambient, "CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (path,))
    return path


def test_claude_managed_gateway_reads_base_url_and_credential(clean_env, monkeypatch) -> None:
    """An isaac-style settings file yields (base_url, has_credential=True)."""
    _write_managed_settings(clean_env, monkeypatch, _ISAAC_CLAUDE_SETTINGS)
    base_url, has_credential = ambient.claude_managed_gateway()
    assert base_url == "https://dbc-test.cloud.databricks.com/ai-gateway/anthropic"
    assert has_credential is True


def test_claude_managed_gateway_detected_as_subscription_not_cli_config(
    clean_env, monkeypatch
) -> None:
    """The managed gateway surfaces as a `claude` SUBSCRIPTION, never `cli-config`.

    This is the load-bearing safety property: a `cli-config cli:claude` entry is
    a poison pill an older runner's parser rejects, breaking every turn. Failure
    here means the revert's root cause has been reintroduced.
    """
    _write_managed_settings(clean_env, monkeypatch, _ISAAC_CLAUDE_SETTINGS)
    detected = detect_providers()
    assert [(d.name, d.kind, d.family) for d in detected] == [
        ("claude", "subscription", "anthropic")
    ]
    assert detected[0].source == "Claude Code managed settings"
    assert all(d.kind != "cli-config" or d.name != "claude" for d in detected)


def test_claude_managed_gateway_wins_over_cli_login_no_double_count(
    clean_env, monkeypatch
) -> None:
    """Gateway present AND `claude auth status` logged-in → ONE claude subscription.

    `claude auth status` reports a managed apiKeyHelper as logged in, so the two
    signals describe the same credential; detection must not emit it twice.
    """
    from omnigent.onboarding import harness_install

    monkeypatch.setattr(harness_install, "harness_cli_logged_in", lambda key: True)
    _write_managed_settings(clean_env, monkeypatch, _ISAAC_CLAUDE_SETTINGS)
    claude_rows = [d for d in detect_providers() if d.name == "claude"]
    assert len(claude_rows) == 1
    assert claude_rows[0].source == "Claude Code managed settings"


def test_claude_cli_login_still_detected_without_managed_gateway(clean_env, monkeypatch) -> None:
    """With no managed gateway, an ordinary CLI login is still detected."""
    from omnigent.onboarding import harness_install

    monkeypatch.setattr(harness_install, "harness_cli_logged_in", lambda key: True)
    monkeypatch.setattr(ambient.sys, "platform", "darwin")
    monkeypatch.setattr(ambient, "CLAUDE_CODE_MANAGED_SETTINGS_PATHS", ())
    claude_rows = [d for d in detect_providers() if d.name == "claude"]
    assert [(d.kind, d.source) for d in claude_rows] == [("subscription", "claude CLI login")]


def test_claude_managed_gateway_synthesizes_a_subscription_entry(clean_env, monkeypatch) -> None:
    """The adopted/synthesized entry is a plain subscription — old-parser-safe.

    Proves the shape written to (and merged into) config.yaml is
    `{kind: subscription, cli: claude}` — a value every released parser accepts —
    with NO `cli-config` / `model_provider` / new field.
    """
    from omnigent.onboarding.detected import synthesize_detected_entries

    _write_managed_settings(clean_env, monkeypatch, _ISAAC_CLAUDE_SETTINGS)
    entries = synthesize_detected_entries(detect_providers())
    assert entries["claude"] == {"kind": "subscription", "cli": "claude"}


@pytest.mark.parametrize(
    "payload,expected",
    [
        (_ISAAC_CLAUDE_SETTINGS, "Databricks Unity Gateway"),
        (
            {
                "env": {"ANTHROPIC_BASE_URL": "https://llm.corp.example.com/v1"},
                "apiKeyHelper": "print-token",
            },
            "llm.corp.example.com",
        ),
        ({"apiKeyHelper": "print-token"}, "Claude Code gateway"),  # helper, no base URL
        ({"env": {"ANTHROPIC_BASE_URL": "https://x.cloud.databricks.com/ai-gateway/a"}}, None),
        ({"env": {"MCP_TOOL_TIMEOUT": "1"}}, None),
    ],
)
def test_claude_managed_gateway_display_name(
    clean_env, monkeypatch, payload: object, expected: object
) -> None:
    """The display label reflects the backing; None when no credential is delivered."""
    _write_managed_settings(clean_env, monkeypatch, payload)
    assert ambient.claude_managed_gateway_display_name() == expected


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (_ISAAC_CLAUDE_SETTINGS, "https://dbc-test.cloud.databricks.com/ai-gateway/anthropic"),
        ({"env": {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"}, "apiKeyHelper": "t"}, None),
        ({"env": {"ANTHROPIC_BASE_URL": "https://gw.example/anthropic"}}, None),
        ({"apiKeyHelper": "print-token"}, None),
    ],
)
def test_claude_managed_gateway_routes(
    clean_env, monkeypatch, payload: object, expected: str | None
) -> None:
    """Only a credentialed, non-Anthropic managed gateway owns Claude routing."""
    _write_managed_settings(clean_env, monkeypatch, payload)
    assert ambient.claude_managed_gateway_routes() == expected


def test_claude_managed_gateway_missing_file_is_graceful(clean_env, monkeypatch) -> None:
    """An absent settings file yields (None, False) rather than raising."""
    monkeypatch.setattr(ambient, "CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (clean_env / "nope.json",))
    assert ambient.claude_managed_gateway() == (None, False)
    assert [d for d in detect_providers() if d.name == "claude"] == []


def test_claude_managed_gateway_first_readable_file_decides(clean_env, monkeypatch) -> None:
    """A higher-precedence file without a gateway is not overridden by a lower one."""
    import json

    high = clean_env / "high.json"
    high.write_text(json.dumps({"env": {"MCP_TOOL_TIMEOUT": "1"}}))
    low = clean_env / "low.json"
    low.write_text(json.dumps(_ISAAC_CLAUDE_SETTINGS))
    monkeypatch.setattr(ambient, "CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (high, low))
    assert ambient.claude_managed_gateway() == (None, False)


def _claude_code_managed_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    managed_dir = tmp_path / "claude-code"
    managed_dir.mkdir()
    monkeypatch.setattr(
        ambient, "CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (managed_dir / "managed-settings.json",)
    )
    return managed_dir


def test_claude_code_managed_mcp_presence_counts_unparseable_file(tmp_path, monkeypatch) -> None:
    """An unparseable file still counts as deployed, as it does for Claude Code."""
    managed_dir = _claude_code_managed_dir(tmp_path, monkeypatch)
    assert not ambient.claude_code_managed_mcp_present()

    (managed_dir / "managed-mcp.json").write_text("not json")
    assert ambient.claude_code_managed_mcp_present()


@pytest.mark.parametrize(
    ("platform", "own_dir", "other_dir"),
    [("darwin", "macos", "linux"), ("linux", "linux", "macos")],
)
def test_claude_code_managed_mcp_reads_only_this_platforms_directory(
    tmp_path, monkeypatch, platform: str, own_dir: str, other_dir: str
) -> None:
    managed_dirs = {"macos": tmp_path / "macos", "linux": tmp_path / "linux"}
    for managed_dir in managed_dirs.values():
        managed_dir.mkdir()
    monkeypatch.setattr(ambient, "_CLAUDE_CODE_MACOS_MANAGED_DIR", managed_dirs["macos"])
    monkeypatch.setattr(ambient, "_CLAUDE_CODE_LINUX_MANAGED_DIR", managed_dirs["linux"])
    monkeypatch.setattr(
        ambient,
        "CLAUDE_CODE_MANAGED_SETTINGS_PATHS",
        tuple(managed_dir / "managed-settings.json" for managed_dir in managed_dirs.values()),
    )
    monkeypatch.setattr(ambient.sys, "platform", platform)

    assert ambient.claude_code_managed_mcp_paths() == (managed_dirs[own_dir] / "managed-mcp.json",)
    (managed_dirs[other_dir] / "managed-mcp.json").write_text("{}")
    assert not ambient.claude_code_managed_mcp_present()
    (managed_dirs[own_dir] / "managed-mcp.json").write_text("{}")
    assert ambient.claude_code_managed_mcp_present()


@pytest.mark.skipif(
    not hasattr(os, "geteuid") or os.geteuid() == 0, reason="needs file permissions"
)
def test_claude_code_managed_mcp_presence_follows_permission_errors(tmp_path, monkeypatch) -> None:
    """An unreadable file still counts, but one in an unsearchable directory does not."""
    managed_dir = _claude_code_managed_dir(tmp_path, monkeypatch)
    managed_mcp = managed_dir / "managed-mcp.json"
    managed_mcp.write_text("{}")
    managed_mcp.chmod(0)
    assert ambient.claude_code_managed_mcp_present()

    managed_dir.chmod(0)
    try:
        assert not ambient.claude_code_managed_mcp_present()
    finally:
        managed_dir.chmod(0o700)


@pytest.mark.parametrize(
    ("options", "expected_options", "disabled_models"),
    [
        (
            [
                {"model": " gateway-opus ", "label": " Opus "},
                {"model": "gateway-sonnet", "label": "Sonnet"},
            ],
            (("gateway-opus", "Opus"), ("gateway-sonnet", "Sonnet")),
            (),
        ),
        ([], (), ()),
        (
            [
                {"model": "disabled", "disabled": True},
                {"model": "enabled", "disabled": False},
                {"model": "literal", "disabled": "true"},
            ],
            (("enabled", "enabled"), ("literal", "literal")),
            ("disabled",),
        ),
        ([{"model": " disabled ", "disabled": True}], (), ("disabled",)),
        ([None, {}, {"model": 1}, {"model": " "}, {"model": "bad", "label": None}], (), ()),
    ],
    ids=["options", "empty", "availability", "disabled-only", "invalid-rows"],
)
def test_claude_managed_model_picker_reads_replacement_options(
    tmp_path: Path,
    options: list[object],
    expected_options: tuple[tuple[str, str], ...],
    disabled_models: tuple[str, ...],
) -> None:
    path = tmp_path / "managed-settings.json"
    path.write_text(
        json.dumps(
            {
                "modelPicker": {
                    "options": options,
                    "replaceBuiltInOptions": True,
                }
            }
        )
    )

    assert ambient.claude_managed_model_picker((path,)) == ambient.ClaudeManagedModelPicker(
        options=expected_options, disabled_models=disabled_models
    )


@pytest.mark.parametrize(
    ("settings", "expected"),
    [
        ({"env": {"ANTHROPIC_MODEL": " pinned "}, "model": "saved"}, "pinned"),
        ({"model": " saved "}, "saved"),
        ({"env": {"ANTHROPIC_MODEL": " "}, "model": "saved"}, "saved"),
        ({"env": None, "model": "saved"}, "saved"),
        ({"env": {"ANTHROPIC_DEFAULT_OPUS_MODEL": "gateway-opus"}}, None),
        ({"env": {"ANTHROPIC_MODEL": 1}, "model": False}, None),
    ],
)
def test_claude_managed_model_picker_uses_only_explicit_default(
    tmp_path: Path, settings: dict[str, object], expected: str | None
) -> None:
    path = tmp_path / "managed-settings.json"
    path.write_text(
        json.dumps(
            {
                **settings,
                "modelPicker": {
                    "replaceBuiltInOptions": True,
                    "options": [{"model": "gateway-opus"}],
                },
            }
        )
    )

    assert ambient.claude_managed_model_picker((path,)) == ambient.ClaudeManagedModelPicker(
        options=(("gateway-opus", "gateway-opus"),), default_model=expected
    )


@pytest.mark.parametrize(
    ("high_contents", "expected"),
    [
        (None, ambient.ClaudeManagedModelPicker((("low-model", "Low"),))),
        ("{", ambient.ClaudeManagedModelPicker((("low-model", "Low"),))),
        ("[]", ambient.ClaudeManagedModelPicker((("low-model", "Low"),))),
        ("directory", ambient.ClaudeManagedModelPicker((("low-model", "Low"),))),
        ("{}", None),
        ('{"modelPicker": {"replaceBuiltInOptions": false, "options": []}}', None),
        ('{"modelPicker": {"replaceBuiltInOptions": 1, "options": []}}', None),
        ('{"modelPicker": {"replaceBuiltInOptions": true, "options": {}}}', None),
        (
            '{"modelPicker": {"replaceBuiltInOptions": true, "options": []}}',
            ambient.ClaudeManagedModelPicker(()),
        ),
    ],
    ids=[
        "missing",
        "invalid-json",
        "non-object",
        "unreadable",
        "no-picker",
        "additive",
        "non-boolean",
        "invalid-options",
        "empty",
    ],
)
def test_claude_managed_model_picker_first_readable_object_decides(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    high_contents: str | None,
    expected: ambient.ClaudeManagedModelPicker | None,
) -> None:
    high = tmp_path / "high.json"
    if high_contents == "directory":
        high.mkdir()
    elif high_contents is not None:
        high.write_text(high_contents)
    low = tmp_path / "low.json"
    low.write_text(
        json.dumps(
            {
                "modelPicker": {
                    "replaceBuiltInOptions": True,
                    "options": [{"model": "low-model", "label": "Low"}],
                }
            }
        )
    )
    monkeypatch.setattr(ambient, "CLAUDE_CODE_MANAGED_SETTINGS_PATHS", (high, low))

    assert ambient.claude_managed_model_picker() == expected
    assert ambient.claude_managed_model_picker((tmp_path / "absent.json",)) is None

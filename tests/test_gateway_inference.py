from __future__ import annotations

import json
from typing import Any

import pytest

from omnigent import gateway_inference
from omnigent.databricks_ai_gateway import (
    is_databricks_ai_gateway_url,
    is_databricks_workspace_url,
)
from omnigent.gateway_inference import (
    CLAUDE_GATEWAY_HARNESSES,
    CODEX_GATEWAY_HARNESSES,
    claude_gateway_inference_backed,
    codex_gateway_inference_backed,
    gateway_backs_static_table,
    gateway_inference_map,
    gateway_inference_reports,
    gateway_inference_state,
    not_gateway_backed,
)
from omnigent.harnesses.claude_native import main as claude_native
from omnigent.harnesses.claude_native.main import ClaudeNativeUcodeConfig
from omnigent.harnesses.codex_native import app_server as codex_native_app_server
from omnigent.harnesses.codex_native.app_server import (
    NativeCodexLaunch,
    native_codex_launch_base_url,
)
from omnigent.inner import codex_executor

_GATEWAY_CODEX_URL = "https://example.cloud.databricks.com/ai-gateway/codex/v1"
_GATEWAY_ANTHROPIC_URL = "https://example.cloud.databricks.com/ai-gateway/anthropic"


def _stub_claude(
    monkeypatch: pytest.MonkeyPatch,
    config: ClaudeNativeUcodeConfig | None,
) -> list[dict[str, Any]]:
    calls: list[dict[str, Any]] = []

    def _resolve(**kwargs: Any) -> ClaudeNativeUcodeConfig | None:
        calls.append(kwargs)
        return config

    monkeypatch.setattr(claude_native, "resolve_native_claude_config", _resolve)
    return calls


def _stub_managed_settings(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
    payload: dict[str, Any] | None,
) -> None:
    if payload is None:
        paths: tuple[Any, ...] = (tmp_path / "absent.json",)
    else:
        settings = tmp_path / "managed-settings.json"
        settings.write_text(json.dumps(payload), encoding="utf-8")
        paths = (settings,)
    monkeypatch.setattr(claude_native, "_CLAUDE_CODE_MANAGED_SETTINGS_PATHS", paths)


def _stub_codex(monkeypatch: pytest.MonkeyPatch, launch: NativeCodexLaunch) -> None:
    monkeypatch.setattr(
        codex_native_app_server,
        "resolve_native_codex_launch",
        lambda **_kwargs: launch,
    )


def test_claude_gateway_backed_for_gateway_env_with_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls = _stub_claude(
        monkeypatch,
        ClaudeNativeUcodeConfig(
            env={"ANTHROPIC_BASE_URL": _GATEWAY_ANTHROPIC_URL},
            api_key_helper="databricks auth token --profile dev",
        ),
    )

    assert claude_gateway_inference_backed() is True
    assert calls == [{"spec": None, "refresh_models": False}]


def test_claude_not_gateway_backed_for_resolved_non_databricks_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    _stub_claude(
        monkeypatch,
        ClaudeNativeUcodeConfig(
            env={"ANTHROPIC_BASE_URL": "https://api.anthropic.com"},
            api_key_helper="databricks auth token --profile dev",
        ),
    )
    _stub_managed_settings(monkeypatch, tmp_path, None)

    assert claude_gateway_inference_backed() is False


def test_claude_not_gateway_backed_without_api_key_helper(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    _stub_claude(
        monkeypatch,
        ClaudeNativeUcodeConfig(env={"ANTHROPIC_BASE_URL": _GATEWAY_ANTHROPIC_URL}),
    )
    _stub_managed_settings(monkeypatch, tmp_path, None)

    assert claude_gateway_inference_backed() is False


def test_claude_not_gateway_backed_for_bedrock(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    _stub_claude(
        monkeypatch,
        ClaudeNativeUcodeConfig(
            env={
                "ANTHROPIC_BEDROCK_BASE_URL": "https://bedrock-runtime.us-east-1.amazonaws.com",
                "CLAUDE_CODE_USE_BEDROCK": "1",
            },
        ),
    )
    _stub_managed_settings(monkeypatch, tmp_path, None)

    assert claude_gateway_inference_backed() is False


def test_claude_not_gateway_backed_for_cli_login(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    _stub_claude(monkeypatch, None)
    _stub_managed_settings(monkeypatch, tmp_path, None)

    assert claude_gateway_inference_backed() is False


def test_claude_gateway_backed_for_subscription_with_managed_helper(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    _stub_claude(monkeypatch, None)
    _stub_managed_settings(
        monkeypatch,
        tmp_path,
        {
            "env": {"ANTHROPIC_BASE_URL": _GATEWAY_ANTHROPIC_URL},
            "apiKeyHelper": "jq -r '.access_token' ~/.databricks/model-serving-token.json",
        },
    )

    assert claude_gateway_inference_backed() is True


def test_claude_gateway_backed_for_subscription_with_use_gateway_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    _stub_claude(monkeypatch, None)
    _stub_managed_settings(
        monkeypatch,
        tmp_path,
        {
            "env": {
                "ANTHROPIC_BASE_URL": _GATEWAY_ANTHROPIC_URL,
                "CLAUDE_CODE_USE_GATEWAY": "1",
            }
        },
    )

    assert claude_gateway_inference_backed() is True


def test_claude_not_gateway_backed_for_managed_non_databricks_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    _stub_claude(monkeypatch, None)
    _stub_managed_settings(
        monkeypatch,
        tmp_path,
        {
            "env": {"ANTHROPIC_BASE_URL": "https://api.anthropic.com"},
            "apiKeyHelper": "jq -r '.access_token' ~/.databricks/model-serving-token.json",
        },
    )

    assert claude_gateway_inference_backed() is False


def test_codex_gateway_backed_for_databricks_profile(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Any
) -> None:
    # A profile launch's base URL is read from ucode state first; keep it empty here.
    monkeypatch.setattr("omnigent.onboarding.ucode_state._STATE_PATH", tmp_path / "state.json")
    monkeypatch.setattr(
        codex_native_app_server,
        "_databricks_gateway_host",
        lambda _profile: "https://example.cloud.databricks.com/",
    )
    _stub_codex(
        monkeypatch,
        NativeCodexLaunch(config_overrides=[], model=None, profile="dev"),
    )

    assert codex_gateway_inference_backed() is True


def test_codex_not_gateway_backed_for_non_databricks_provider(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    overrides = codex_executor._provider_codex_config_overrides(
        model="qwen/qwen3.7-plus",
        base_url="https://openrouter.ai/api/v1",
        auth_command="printf %s sk-test",
        wire_api="chat",
    )
    _stub_codex(
        monkeypatch,
        NativeCodexLaunch(config_overrides=overrides, model=None, profile=None),
    )

    assert codex_gateway_inference_backed() is False


def test_codex_not_gateway_backed_for_cli_login(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    _stub_codex_dismissed(monkeypatch, False)
    _stub_codex(
        monkeypatch,
        NativeCodexLaunch(config_overrides=[], model=None, profile=None),
    )

    assert codex_gateway_inference_backed() is False


def test_codex_not_gateway_backed_when_profile_has_no_host(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(codex_native_app_server, "_databricks_gateway_host", lambda _profile: None)
    _stub_codex(
        monkeypatch,
        NativeCodexLaunch(config_overrides=[], model=None, profile="dev"),
    )

    assert codex_gateway_inference_backed() is False


def _write_codex_config(tmp_path: Any, providers_toml: str) -> None:
    (tmp_path / "config.toml").write_text(providers_toml, encoding="utf-8")


def test_codex_gateway_backed_for_cli_config_provider(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    _write_codex_config(
        tmp_path,
        f'[model_providers.Databricks]\nbase_url = "{_GATEWAY_CODEX_URL}"\n',
    )
    _stub_codex(
        monkeypatch,
        NativeCodexLaunch(
            config_overrides=['model_provider="Databricks"'], model=None, profile=None
        ),
    )

    assert codex_gateway_inference_backed() is True


def test_codex_not_gateway_backed_for_cli_config_non_databricks_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    _write_codex_config(
        tmp_path,
        '[model_providers.Databricks]\nbase_url = "https://api.openai.com/v1"\n',
    )
    _stub_codex(
        monkeypatch,
        NativeCodexLaunch(
            config_overrides=['model_provider="Databricks"'], model=None, profile=None
        ),
    )

    assert codex_gateway_inference_backed() is False


def test_codex_not_gateway_backed_for_cli_config_missing_provider_table(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    _write_codex_config(
        tmp_path,
        f'[model_providers.Other]\nbase_url = "{_GATEWAY_CODEX_URL}"\n',
    )
    _stub_codex(
        monkeypatch,
        NativeCodexLaunch(
            config_overrides=['model_provider="Databricks"'], model=None, profile=None
        ),
    )

    assert codex_gateway_inference_backed() is False


def _stub_codex_dismissed(monkeypatch: pytest.MonkeyPatch, dismissed: bool) -> None:
    from omnigent.onboarding import detected

    monkeypatch.setattr(detected, "codex_config_provider_dismissed", lambda _config: dismissed)


def test_codex_gateway_backed_for_config_default_provider(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    _stub_codex_dismissed(monkeypatch, False)
    _write_codex_config(
        tmp_path,
        f'model_provider = "Databricks"\n'
        f'[model_providers.Databricks]\nbase_url = "{_GATEWAY_CODEX_URL}"\n',
    )
    _stub_codex(
        monkeypatch,
        NativeCodexLaunch(config_overrides=[], model=None, profile=None),
    )

    assert codex_gateway_inference_backed() is True


def test_codex_not_gateway_backed_for_config_default_when_dismissed(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    _stub_codex_dismissed(monkeypatch, True)
    _write_codex_config(
        tmp_path,
        f'model_provider = "Databricks"\n'
        f'[model_providers.Databricks]\nbase_url = "{_GATEWAY_CODEX_URL}"\n',
    )
    _stub_codex(
        monkeypatch,
        NativeCodexLaunch(config_overrides=[], model=None, profile=None),
    )

    assert codex_gateway_inference_backed() is False


def test_codex_not_gateway_backed_for_explicit_openai_ignores_config_default(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    _stub_codex_dismissed(monkeypatch, False)
    _write_codex_config(
        tmp_path,
        f'model_provider = "Databricks"\n'
        f'[model_providers.Databricks]\nbase_url = "{_GATEWAY_CODEX_URL}"\n',
    )
    _stub_codex(
        monkeypatch,
        NativeCodexLaunch(config_overrides=['model_provider="openai"'], model=None, profile=None),
    )

    assert codex_gateway_inference_backed() is False


def test_codex_not_gateway_backed_for_config_default_non_databricks_url(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    _stub_codex_dismissed(monkeypatch, False)
    _write_codex_config(
        tmp_path,
        'model_provider = "OpenAI"\n[model_providers.OpenAI]\nbase_url = "https://api.openai.com/v1"\n',
    )
    _stub_codex(
        monkeypatch,
        NativeCodexLaunch(config_overrides=[], model=None, profile=None),
    )

    assert codex_gateway_inference_backed() is False


def test_codex_not_gateway_backed_for_config_default_without_top_level_provider(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    _stub_codex_dismissed(monkeypatch, False)
    _write_codex_config(
        tmp_path,
        f'[model_providers.Databricks]\nbase_url = "{_GATEWAY_CODEX_URL}"\n',
    )
    _stub_codex(
        monkeypatch,
        NativeCodexLaunch(config_overrides=[], model=None, profile=None),
    )

    assert codex_gateway_inference_backed() is False


def test_launch_base_url_extracts_generated_databricks_override() -> None:
    overrides = codex_executor._databricks_codex_config_overrides(
        model="databricks-gpt-5-5",
        base_url=_GATEWAY_CODEX_URL,
        auth_command="databricks auth token --profile dev",
    )
    launch = NativeCodexLaunch(config_overrides=overrides, model=None, profile=None)

    assert native_codex_launch_base_url(launch) == _GATEWAY_CODEX_URL


def test_launch_base_url_follows_ucode_state_for_a_profile_launch(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    """A profile launch reports ucode's gateway when ucode configured the profile's host."""
    host = "https://example.cloud.databricks.com"
    ucode_url = "https://ucode-gateway.example.com/codex/v1"
    cfg_path = tmp_path / "databrickscfg"
    cfg_path.write_text(f"[oss]\nhost = {host}\nauth_type = databricks-cli\n", encoding="utf-8")
    monkeypatch.setenv("DATABRICKS_CONFIG_FILE", str(cfg_path))
    state_path = tmp_path / "ucode-state.json"
    monkeypatch.setattr("omnigent.onboarding.ucode_state._STATE_PATH", state_path)
    launch = NativeCodexLaunch(config_overrides=[], model=None, profile="oss")

    assert native_codex_launch_base_url(launch) == f"{host}/ai-gateway/codex/v1"

    codex = {"base_url": ucode_url, "auth_command": "ug auth-token --profile ug-oauth-example"}
    state_path.write_text(json.dumps({"workspaces": {host: {"agents": {"codex": codex}}}}))

    assert native_codex_launch_base_url(launch) == ucode_url


def test_launch_base_url_none_for_cli_config_provider_name_only(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Any,
) -> None:
    monkeypatch.setenv("CODEX_HOME", str(tmp_path))
    launch = NativeCodexLaunch(
        config_overrides=['model_provider="my_custom"'],
        model=None,
        profile=None,
    )

    assert native_codex_launch_base_url(launch) is None


def test_codex_not_gateway_backed_for_non_codex_gateway_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    overrides = codex_executor._provider_codex_config_overrides(
        model=None,
        base_url=_GATEWAY_ANTHROPIC_URL,
        auth_command="printf %s token",
        wire_api="responses",
    )
    _stub_codex(
        monkeypatch,
        NativeCodexLaunch(config_overrides=overrides, model=None, profile=None),
    )

    assert codex_gateway_inference_backed() is False


def test_gateway_inference_map_fans_out_over_every_spelling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(gateway_inference, "claude_gateway_inference_backed", lambda: True)
    monkeypatch.setattr(gateway_inference, "codex_gateway_inference_backed", lambda: False)

    result = gateway_inference_map()

    assert result == {
        **dict.fromkeys(CLAUDE_GATEWAY_HARNESSES, True),
        **dict.fromkeys(CODEX_GATEWAY_HARNESSES, False),
    }
    assert set(result) == {
        "claude-native",
        "native-claude",
        "codex",
        "codex-native",
        "native-codex",
    }


def test_gateway_inference_map_omits_a_family_whose_check_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom() -> bool:
        raise RuntimeError("no databricks config")

    monkeypatch.setattr(gateway_inference, "claude_gateway_inference_backed", _boom)
    monkeypatch.setattr(gateway_inference, "codex_gateway_inference_backed", lambda: True)

    result = gateway_inference_map()

    assert result == dict.fromkeys(CODEX_GATEWAY_HARNESSES, True)
    assert not any(spelling in result for spelling in CLAUDE_GATEWAY_HARNESSES)


# ── Reading a reported map back ─────────────────────────────────────────────
#
# The server and the CLI both hold a harness id and a host's reported map, and
# both must tell "not gateway-backed" apart from "the host said nothing".


@pytest.mark.parametrize(
    ("gateway", "harness", "expected"),
    [
        ({"codex-native": False}, "codex-native", False),
        ({"codex-native": True}, "codex-native", True),
        # Any spelling of the family finds the family's entry, including the
        # reversed aliases that never canonicalize back.
        ({"codex": False}, "native-codex", False),
        ({"native-claude": True}, "claude-native", True),
        # Unknown: an absent entry, an absent map, and a bare family name (never
        # a key the host emits) all read as "could not tell".
        ({"claude-native": True}, "codex-native", None),
        (None, "codex-native", None),
        ({}, "codex-native", None),
        ({"claude": False}, "claude-native", None),
        # A harness in neither family has no fan-out to fall back on.
        ({"pi-native": False}, "pi-native", False),
        ({"pi-native": False}, "cursor-native", None),
    ],
)
def test_gateway_inference_state_reads_any_spelling_of_the_family(
    gateway: dict[str, Any] | None,
    harness: str,
    expected: bool | None,
) -> None:
    assert gateway_inference_state(gateway, harness) is expected


def test_not_gateway_backed_names_only_the_explicit_false_arms() -> None:
    arms = ("claude-native", "codex-native")
    # Claude Code on the Unity Gateway, Codex on a personal ChatGPT subscription.
    assert not_gateway_backed({"claude-native": True, "codex-native": False}, arms) == [
        "codex-native"
    ]
    assert not_gateway_backed({"claude-native": False, "codex-native": False}, arms) == list(arms)
    assert not_gateway_backed({"claude-native": True, "codex-native": True}, arms) == []
    # Unknown keeps every option: an older host must not silently lose routing.
    assert not_gateway_backed(None, arms) == []
    assert not_gateway_backed({"claude-native": True}, arms) == []


def test_only_the_native_families_are_reported() -> None:
    # A reported map carries the native Claude/Codex families, in any spelling.
    assert gateway_inference_reports("claude-native")
    assert gateway_inference_reports("native-codex")
    # claude-sdk and pi are never evaluated, so a host never names them.
    assert not gateway_inference_reports("claude-sdk")
    assert not gateway_inference_reports("pi")


def test_static_table_declines_the_sdk_on_an_off_gateway_host() -> None:
    # A host that reported its families and backs none with the gateway is off
    # the gateway; its claude-sdk/pi launch cannot reach a databricks-* id.
    off_gateway = {"claude-native": False, "codex-native": False}
    assert not gateway_backs_static_table(off_gateway, ("claude-sdk",))
    assert not gateway_backs_static_table(off_gateway, ("pi",))
    # An explicit False on any native arm declines the whole menu.
    assert not gateway_backs_static_table(
        {"codex-native": False}, ("claude-native", "codex-native")
    )


def test_static_table_stays_lenient_until_a_host_proves_off_gateway() -> None:
    # No report yet (older host, none bound) keeps every option, the SDK too.
    assert gateway_backs_static_table(None, ("claude-sdk",))
    assert gateway_backs_static_table({}, ("pi",))
    # A reportable family a host has not named is only unknown, not off-gateway.
    assert gateway_backs_static_table({"claude-native": False}, ("codex-native",))
    # A host that backs any family can reach the gateway, so the SDK keeps the
    # table too, and an explicitly backed native family always does.
    assert gateway_backs_static_table({"claude-native": True}, ("claude-sdk",))
    assert gateway_backs_static_table(
        {"claude-native": True, "codex-native": True}, ("claude-native",)
    )
    # An explicit SDK/pi report wins over the host-wide heuristic either way.
    assert gateway_backs_static_table(
        {"claude-native": False, "claude-sdk": True}, ("claude-sdk",)
    )
    assert not gateway_backs_static_table({"claude-native": True, "pi": False}, ("pi",))


@pytest.mark.parametrize(
    "gateway_url",
    [
        # Canonical dedicated-subdomain gateway, and the staging variant.
        "https://wkspc.ai-gateway.cloud.databricks.com/codex/v1",
        "https://wkspc.ai-gateway.staging.cloud.databricks.com/codex/v1",
        # Azure / GCP parent domains.
        "https://wkspc.ai-gateway.azuredatabricks.net/codex/v1",
        "https://wkspc.ai-gateway.gcp.databricks.com/codex/v1",
        # Workspace-hosted shape: no ai-gateway label, but the path prefix.
        "https://wkspc.cloud.databricks.com/ai-gateway/codex/v1",
    ],
)
def test_gateway_url_accepts_databricks_owned_hosts(gateway_url: str) -> None:
    assert is_databricks_ai_gateway_url(gateway_url) is True


@pytest.mark.parametrize(
    "gateway_url",
    [
        # The trusted domain appears mid-host; .evil.test really owns it.
        "https://x.ai-gateway.cloud.databricks.com.evil.test/codex/v1",
        # Label-boundary look-alikes: a string-suffix test on the bare parent
        # domain (no leading dot) would accept both of these.
        "https://evilcloud.databricks.com/ai-gateway/codex/v1",
        "https://ai-gateway.notazuredatabricks.net/codex/v1",
        # The parent domain itself is not a workspace subdomain.
        "https://cloud.databricks.com/ai-gateway/codex/v1",
        # Trusted host, but neither gateway shape (no label, no path prefix).
        "https://wkspc.cloud.databricks.com/codex/v1",
        # ai-gateway only as part of a label.
        "https://my-ai-gateway-proxy.cloud.databricks.com/codex/v1",
        # Right host, plaintext http — the bearer must never go over http.
        "http://wkspc.ai-gateway.cloud.databricks.com/codex/v1",
        # Both markers in the path of a foreign host.
        "https://evil.test/databricks/ai-gateway/codex/v1",
        "not-a-url",
        "",
    ],
)
def test_gateway_url_rejects_lookalike_hosts(gateway_url: str) -> None:
    assert is_databricks_ai_gateway_url(gateway_url) is False


@pytest.mark.parametrize(
    ("workspace_url", "expected"),
    [
        ("https://wkspc.example.test", True),
        ("https://wkspc.example.test/", True),
        ("http://wkspc.example.test", False),
        ("https://example.test", False),
        ("https://wkspc.example.test.evil.test", False),
        ("wkspc.example.test", False),
        ("", False),
    ],
)
def test_workspace_url_requires_https_databricks_host(
    monkeypatch: pytest.MonkeyPatch, workspace_url: str, expected: bool
) -> None:
    monkeypatch.setattr(
        "omnigent.databricks_ai_gateway.DATABRICKS_TRUSTED_HOST_SUFFIXES", (".example.test",)
    )
    assert is_databricks_workspace_url(workspace_url) is expected

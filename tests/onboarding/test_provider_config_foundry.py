"""Tests for the ``kind: foundry`` (Microsoft Foundry) provider entry."""

from __future__ import annotations

import pytest

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.onboarding.provider_config import (
    ANTHROPIC_FAMILY,
    FOUNDRY_KIND,
    default_provider_for_harness,
    describe_active_credential,
    get_default_provider,
    load_providers,
    provider_families,
)


def _providers(entry: dict[str, object]) -> dict[str, object]:
    return {"providers": {"foundry": entry}}


def test_resource_derives_claude_endpoint_and_keeps_deployments() -> None:
    """A resource name becomes the Claude endpoint; models stay deployment names."""
    entry = load_providers(
        _providers(
            {
                "kind": "foundry",
                "resource": "team-foundry",
                "default": "true",
                "anthropic": {
                    "models": {"default": "claude-sonnet-5-5", "opus": "claude-opus-5-5"}
                },
            }
        )
    )["foundry"]

    assert entry.kind == FOUNDRY_KIND
    family = entry.family(ANTHROPIC_FAMILY)
    assert family is not None
    assert family.base_url == "https://team-foundry.services.ai.azure.com/anthropic"
    # Entra ID: no secret is stored or resolved.
    assert family.api_key is None
    assert family.api_key_ref is None
    assert family.models == {"default": "claude-sonnet-5-5", "opus": "claude-opus-5-5"}
    assert provider_families(entry) == frozenset({ANTHROPIC_FAMILY})
    assert entry.default_families == frozenset({ANTHROPIC_FAMILY})


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        (
            "https://team-foundry.services.ai.azure.com",
            "https://team-foundry.services.ai.azure.com/anthropic",
        ),
        (
            "https://team-foundry.services.ai.azure.com/anthropic/",
            "https://team-foundry.services.ai.azure.com/anthropic",
        ),
    ],
)
def test_base_url_normalizes_to_claude_endpoint(base_url: str, expected: str) -> None:
    """A full endpoint, with or without ``/anthropic``, resolves to the Claude path."""
    entry = load_providers(_providers({"kind": "foundry", "base_url": base_url}))["foundry"]

    family = entry.family(ANTHROPIC_FAMILY)
    assert family is not None
    assert family.base_url == expected
    assert family.models == {}


def test_api_key_ref_resolves_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """An ``api_key_ref`` at the provider level becomes the family credential."""
    monkeypatch.setenv("TEST_FOUNDRY_KEY", "foundry-key-value")
    entry = load_providers(
        _providers(
            {
                "kind": "foundry",
                "resource": "team-foundry",
                "auth": "api_key",
                "api_key_ref": "env:TEST_FOUNDRY_KEY",
            }
        )
    )["foundry"]

    family = entry.family(ANTHROPIC_FAMILY)
    assert family is not None
    assert family.api_key == "foundry-key-value"


@pytest.mark.parametrize(
    ("entry", "message"),
    [
        ({"kind": "foundry"}, "exactly one of 'resource'"),
        (
            {"kind": "foundry", "resource": "r", "base_url": "https://r.services.ai.azure.com"},
            "exactly one of 'resource'",
        ),
        (
            {"kind": "foundry", "resource": "r.services.ai.azure.com"},
            "not a URL or host name",
        ),
        ({"kind": "foundry", "base_url": "http://r.services.ai.azure.com"}, "https://"),
        (
            {"kind": "foundry", "resource": "r", "auth": "entra", "api_key_ref": "env:K"},
            "cannot be combined with an API key",
        ),
        ({"kind": "foundry", "resource": "r", "auth": "api_key"}, "requires 'api_key_ref'"),
        ({"kind": "foundry", "resource": "r", "auth": "oauth"}, "'auth' must be one of"),
        (
            {"kind": "foundry", "resource": "r", "api_key": "a", "api_key_ref": "env:K"},
            "at most one of",
        ),
        ({"kind": "foundry", "resource": "r", "auth_command": "az"}, "auth_command"),
        (
            {"kind": "foundry", "resource": "r", "openai": {"models": {"default": "gpt"}}},
            "supports only the 'anthropic' family",
        ),
        (
            {"kind": "foundry", "resource": "r", "anthropic": {"api_key_ref": "env:K"}},
            "at the provider level",
        ),
        (
            {"kind": "foundry", "resource": "r", "anthropic": {"models": ["claude"]}},
            "must map a tier",
        ),
    ],
)
def test_invalid_entries_fail_loud(entry: dict[str, object], message: str) -> None:
    """Malformed Foundry entries raise an input error naming the fix."""
    with pytest.raises(OmnigentError) as exc:
        load_providers(_providers(entry))
    assert exc.value.code == ErrorCode.INVALID_INPUT
    assert message in str(exc.value)


def test_foundry_rejected_for_non_native_harnesses() -> None:
    """Foundry mode is native ``omnigent claude`` only; other harnesses fail loud."""
    from omnigent.runtime.workflow import configure_agent_harness_with_provider

    entry = load_providers(_providers({"kind": "foundry", "resource": "team-foundry"}))["foundry"]
    for harness in ("claude-sdk", "pi", "codex"):
        env: dict[str, str] = {}
        with pytest.raises(OmnigentError) as exc:
            configure_agent_harness_with_provider(env, entry, harness_type=harness)
        assert exc.value.code == ErrorCode.INVALID_INPUT
        assert env == {}


def test_pi_skips_foundry_default() -> None:
    """A Foundry Claude default is never handed to pi, which would reject it."""
    config = _providers({"kind": "foundry", "resource": "team-foundry", "default": "true"})

    assert get_default_provider(config, ANTHROPIC_FAMILY) is not None
    assert default_provider_for_harness(config, "pi") is None
    native_default = default_provider_for_harness(config, "claude-native")
    assert native_default is not None
    assert native_default.name == "foundry"


def test_credential_readout_names_entra_without_a_key() -> None:
    """The credential readout reports Entra ID instead of failing on no key."""
    config = _providers(
        {
            "kind": "foundry",
            "resource": "team-foundry",
            "default": "true",
            "anthropic": {"models": {"default": "claude-sonnet-5-5"}},
        }
    )

    credential = describe_active_credential(config, "claude-native")

    assert credential is not None
    assert credential.kind == FOUNDRY_KIND
    assert credential.source == "Microsoft Entra ID (Azure credential chain)"
    assert credential.model == "claude-sonnet-5-5"
    assert credential.base_url == "https://team-foundry.services.ai.azure.com/anthropic"

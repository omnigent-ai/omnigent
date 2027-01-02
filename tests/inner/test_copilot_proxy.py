"""Tests for the loopback Copilot proxy and the ``kind: copilot`` provider rewrite."""

from __future__ import annotations

import urllib.error
import urllib.request

import pytest

from omnigent.inner import copilot_proxy
from omnigent.inner.copilot_proxy import CopilotProxy, filter_supported_betas, to_copilot_model_id
from omnigent.onboarding.provider_config import load_providers


@pytest.mark.parametrize(
    ("sent", "expected"),
    [
        ("claude-haiku-4-5-20251001", "claude-haiku-4.5"),
        ("claude-sonnet-4-5", "claude-sonnet-4.5"),
        ("claude-sonnet-5", "claude-sonnet-5"),
        ("claude-sonnet-5.5[1m]", "claude-sonnet-5.5"),
        ("claude-opus-4-6-1m", "claude-opus-4.6-1m"),
        ("claude-3-5-sonnet-20241022", "claude-3.5-sonnet"),
        ("gpt-5.3-codex", "gpt-5.3-codex"),
    ],
)
def test_to_copilot_model_id(sent: str, expected: str) -> None:
    assert to_copilot_model_id(sent) == expected


def test_filter_supported_betas_drops_unknown_flags() -> None:
    header = "claude-code-20250219,interleaved-thinking-2025-05-14,context-management"
    assert filter_supported_betas(header) == "interleaved-thinking-2025-05-14"
    assert filter_supported_betas("claude-code-20250219") is None


def test_proxy_rejects_requests_without_nonce() -> None:
    proxy = CopilotProxy(lambda: None)
    handle = proxy.start()
    try:
        request = urllib.request.Request(f"{handle.base_url}/v1/models")
        with pytest.raises(urllib.error.HTTPError) as denied:
            urllib.request.urlopen(request, timeout=5)
        assert denied.value.code == 401

        authed = urllib.request.Request(
            f"{handle.base_url}/v1/models", headers={"x-api-key": handle.nonce}
        )
        with pytest.raises(urllib.error.HTTPError) as no_token:
            urllib.request.urlopen(authed, timeout=5)
        assert no_token.value.code == 401  # authorized, but no GitHub token configured
    finally:
        proxy.stop()


def test_copilot_provider_becomes_gateway_on_the_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(copilot_proxy, "_shared_proxy", None)
    providers = load_providers({"providers": {"copilot": {"kind": "copilot", "default": "true"}}})
    try:
        entry = providers["copilot"]
        anthropic, openai = entry.families["anthropic"], entry.families["openai"]
        assert entry.kind == "gateway"
        assert anthropic.base_url.startswith("http://127.0.0.1:")
        assert openai.base_url == f"{anthropic.base_url}/v1"
        assert anthropic.api_key == openai.api_key
        assert openai.wire_api == "responses"
    finally:
        if copilot_proxy._shared_proxy is not None:
            copilot_proxy._shared_proxy.stop()

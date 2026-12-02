"""Nonsecret pricing metadata owned by an individual harness invocation."""

from __future__ import annotations

import functools
import hashlib
import hmac
import json
import logging
import os
from collections.abc import Callable, Mapping
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, ParamSpec
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, model_validator

if TYPE_CHECKING:
    from omnigent.llms.context_window import ModelPricing
    from omnigent.onboarding.provider_config import ProviderEntry


def launch_pricing_enabled() -> bool:
    """Keep activation separate from the schema and older-peer compatibility."""
    return os.environ.get("OMNIGENT_LAUNCH_PRICING_CONTEXTS", "").lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


class LaunchPricingRates(BaseModel):
    """The four public rates a provider applied when the process started."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    input_per_million: float = Field(ge=0, allow_inf_nan=False)
    output_per_million: float = Field(ge=0, allow_inf_nan=False)
    cache_read_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    cache_write_per_million: float | None = Field(default=None, ge=0, allow_inf_nan=False)


class LaunchPricingIdentity(BaseModel):
    """An applied provider, or an explicitly unknown CLI-owned selection."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int = Field(default=1, strict=True, ge=1, le=1)
    harness: str
    provider_name: str | None = None
    rates: LaunchPricingRates | None = None

    @model_validator(mode="after")
    def require_named_rates(self) -> LaunchPricingIdentity:
        """An unknown CLI-owned selection cannot acquire a configured provider's rates."""
        if self.provider_name is None and self.rates is not None:
            raise ValueError("unknown launch identity cannot carry provider rates")
        return self

    @classmethod
    def from_provider(cls, harness: str, provider: ProviderEntry) -> LaunchPricingIdentity:
        """Copy identity and public prices without touching credentials or endpoints."""
        from omnigent.onboarding.provider_config import _family_for_harness

        family_name = _family_for_harness(provider, harness)
        family = provider.families.get(family_name) if family_name else None
        pricing = family.pricing if family is not None else None
        return cls(
            harness=harness,
            provider_name=provider.name,
            rates=(
                LaunchPricingRates(
                    input_per_million=pricing.input_per_million,
                    output_per_million=pricing.output_per_million,
                    cache_read_per_million=pricing.cache_read_per_million,
                    cache_write_per_million=pricing.cache_write_per_million,
                )
                if pricing is not None
                else None
            ),
        )

    def resolve_pricing(self, model: str | None) -> ModelPricing | None:
        """Resolve rates before opening the usage transaction, without mutable defaults."""
        from omnigent.llms.context_window import (
            ModelPricing,
            fetch_model_pricing,
        )

        if self.rates is not None:
            rates = self.rates
            pricing = ModelPricing(
                input_per_token=rates.input_per_million / 1_000_000,
                output_per_token=rates.output_per_million / 1_000_000,
                cache_read_per_token=(
                    rates.cache_read_per_million / 1_000_000
                    if rates.cache_read_per_million is not None
                    else None
                ),
                cache_write_per_token=(
                    rates.cache_write_per_million / 1_000_000
                    if rates.cache_write_per_million is not None
                    else None
                ),
            )
        else:
            pricing = fetch_model_pricing(model) if model else None
        return pricing


@dataclass(frozen=True)
class PricingTransport:
    """Private transport inputs; neither their values nor credentials are serialized."""

    harness: str
    base_url: str = field(repr=False)
    auth_command: str = field(repr=False)
    databricks_profile: str | None = field(default=None, kw_only=True, repr=False)

    def fingerprint(self, challenge: str) -> str:
        inputs = [self.harness, self.base_url, self.auth_command]
        if self.databricks_profile is not None:
            inputs.extend(("databricks-profile", self.databricks_profile))
        payload = json.dumps(inputs, separators=(",", ":")).encode()
        return hmac.new(bytes.fromhex(challenge), payload, hashlib.sha256).hexdigest()

    @classmethod
    def claude_sdk_candidate(cls, env: Mapping[str, str]) -> PricingTransport | None:
        """Retain explicit startup inputs without resolving credentials or a CLI default."""
        if env.get("HARNESS_CLAUDE_SDK_GATEWAY", "").strip().lower() not in {"1", "true", "yes"}:
            return None
        base_url = env.get("HARNESS_CLAUDE_SDK_GATEWAY_BASE_URL")
        command = env.get("HARNESS_CLAUDE_SDK_API_KEY_HELPER") or env.get(
            "HARNESS_CLAUDE_SDK_GATEWAY_AUTH_COMMAND"
        )
        profile = env.get("HARNESS_CLAUDE_SDK_DATABRICKS_PROFILE")
        if profile:
            return cls("claude-sdk", base_url or "", command or "", databricks_profile=profile)
        return cls("claude-sdk", base_url, command) if base_url and command else None


class RuntimePricingNegotiation(BaseModel):
    """Private per-worker opt-in, independent of provider names and prices."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int = Field(default=1, strict=True, ge=1, le=1)
    challenge: str = Field(pattern=r"^[0-9a-f]{64}$")


class RuntimePricingReceipt(BaseModel):
    """An opted-in worker's connected transport, with no plaintext configuration."""

    model_config = ConfigDict(extra="forbid", frozen=True)

    version: int = Field(default=1, strict=True, ge=1, le=1)
    issuer_id: UUID
    connection_id: UUID
    sequence: int = Field(strict=True, ge=1, lt=2**32)
    transport_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class LaunchEnvironment(dict[str, str]):
    """Carry parent-owned metadata without adding it to the child's environment."""

    def __init__(
        self,
        env: Mapping[str, str],
        identity: LaunchPricingIdentity,
        *,
        transport: PricingTransport | None = None,
    ) -> None:
        super().__init__(env)
        self.pricing_identity = identity
        self.pricing_transport = transport


@dataclass(frozen=True)
class HarnessInvocation:
    """Stable across transport reconnects and replaced with the actual process."""

    id: str
    sequence: int
    identity: LaunchPricingIdentity
    transport: PricingTransport | None = field(default=None, kw_only=True, repr=False)
    requires_runtime_receipt: bool = field(default=False, kw_only=True)


_selection: ContextVar[list[LaunchPricingIdentity] | None] = ContextVar(
    "launch_pricing_selection", default=None
)
_Params = ParamSpec("_Params")
_logger = logging.getLogger(__name__)


def record_applied_provider(harness: str, provider: ProviderEntry) -> None:
    """Record a selection only after its transport configuration was applied."""
    selected = _selection.get()
    if selected is not None:
        try:
            selected.append(LaunchPricingIdentity.from_provider(harness, provider))
        except (AttributeError, TypeError, ValueError):
            _logger.warning("Applied provider pricing metadata is unavailable")


def capture_launch_environment(
    harness: str,
) -> Callable[[Callable[_Params, dict[str, str]]], Callable[_Params, dict[str, str]]]:
    """Keep provider resolution attached to exactly the spawn environment it built."""

    def decorate(builder: Callable[_Params, dict[str, str]]) -> Callable[_Params, dict[str, str]]:
        @functools.wraps(builder)
        def build(*args: _Params.args, **kwargs: _Params.kwargs) -> dict[str, str]:
            selections: list[LaunchPricingIdentity] = []
            token = _selection.set(selections)
            try:
                env = builder(*args, **kwargs)
            finally:
                _selection.reset(token)
            identity = selections[-1] if selections else LaunchPricingIdentity(harness=harness)
            transport = (
                PricingTransport.claude_sdk_candidate(env)
                if harness == "claude-sdk" and identity.provider_name is not None
                else None
            )
            return LaunchEnvironment(env, identity, transport=transport)

        return build

    return decorate


def preserve_launch_environment(
    original: Mapping[str, str] | None, env: dict[str, str]
) -> dict[str, str]:
    """Preserve captured identity when the runner adds policy and routing variables."""
    if isinstance(original, LaunchEnvironment):
        return LaunchEnvironment(
            env, original.pricing_identity, transport=original.pricing_transport
        )
    return env

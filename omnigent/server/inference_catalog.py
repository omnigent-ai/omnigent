"""Owner-scoped model discovery for immutable managed-sandbox inference profiles."""

from __future__ import annotations

import asyncio
import copy
import shlex
from typing import Any
from urllib.parse import urlsplit

import httpx

from omnigent.errors import ErrorCode, OmnigentError
from omnigent.harness_aliases import canonicalize_harness
from omnigent.inference_config import (
    HarnessInferenceBinding,
    binding_for_harness,
    inference_revision,
    normalize_inference_harness,
    parse_inference_config,
    resolve_bound_provider,
    validate_inference_credentials,
)
from omnigent.models import model_catalog
from omnigent.models.model_catalog import ModelEntry, ResolvedModelProvider
from omnigent.models.model_metadata import ModelCapability, ModelWireAPI
from omnigent.models.model_override import MODEL_OVERRIDE_MAX_LEN, validate_model_override
from omnigent.onboarding.provider_config import ProviderEntry, load_providers, resolve_secret
from omnigent.server.auth import RESERVED_USER_LOCAL
from omnigent.server.databricks_identity import resolve_databricks_token


def _invalid(message: str) -> OmnigentError:
    return OmnigentError(message, code=ErrorCode.INVALID_INPUT)


_MAX_GATEWAY_MODELS = 1024


def _gateway_option(model: str, row: dict[str, Any], default: str) -> dict[str, Any]:
    """Persist only bounded picker metadata from the approved provider row."""
    option: dict[str, Any] = {"id": model, "isDefault": model == default}
    if (label := row.get("displayName")) is not None:
        if not isinstance(label, str) or len(label) > 256:
            raise _invalid("Invalid gateway model display name.")
        option["displayName"] = label
    if (efforts := row.get("supportedReasoningEfforts")) is not None:
        if not isinstance(efforts, list) or len(efforts) > 16:
            raise _invalid("Invalid gateway model reasoning efforts.")
        options = []
        for entry in efforts:
            effort = entry.get("reasoningEffort") if isinstance(entry, dict) else None
            if not isinstance(effort, str) or len(effort) > 32:
                raise _invalid("Invalid gateway model reasoning effort.")
            options.append({"reasoningEffort": effort})
        option["supportedReasoningEfforts"] = options
    return option


def _endpoint(value: object) -> str:
    if not isinstance(value, str):
        raise _invalid("Inference endpoints must be literal HTTP or HTTPS URLs.")
    parsed = urlsplit(value)
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or "$" in value
    ):
        raise _invalid("Inference endpoints must be literal URLs without credentials or queries.")
    return value.rstrip("/")


def _family(provider: ProviderEntry, harness: str, model: str | None = None) -> str:
    canonical = canonicalize_harness(normalize_inference_harness(harness))
    if canonical in {"claude-native", "claude-sdk"}:
        family = "anthropic"
    elif canonical in {
        "codex",
        "codex-native",
        "openai-agents",
        "qwen",
        "jcode",
        "opencode-native",
    }:
        family = "openai"
    elif canonical in {"pi", "pi-native", "acp"}:
        preferred = (
            ("openai", "anthropic")
            if canonical in {"pi", "pi-native"} and model and "claude" not in model.lower()
            else ("anthropic", "openai")
        )
        family = next((name for name in preferred if name in provider.families), "")
    else:
        raise _invalid(f"Harness {harness!r} does not support managed inference profiles.")
    if family not in provider.families:
        raise _invalid(f"Provider {provider.name!r} has no {family} endpoint for {harness!r}.")
    return family


def _wire(provider: ProviderEntry, harness: str, model: str | None = None) -> ModelWireAPI:
    family = _family(provider, harness, model)
    if family == "anthropic":
        return ModelWireAPI.ANTHROPIC_MESSAGES
    protocol = provider.families[family].wire_api
    canonical = canonicalize_harness(normalize_inference_harness(harness))
    if canonical in {"codex", "codex-native"} and protocol == "chat":
        raise _invalid("Codex requires a Responses endpoint; configure wire_api: responses.")
    if canonical in {"opencode-native", "jcode", "qwen"}:
        if protocol == "responses":
            raise _invalid(
                f"{harness} requires a Chat Completions gateway with wire_api: chat. "
                "Configure a separate named gateway provider for this harness."
            )
        return ModelWireAPI.OPENAI_CHAT
    return ModelWireAPI.OPENAI_CHAT if protocol == "chat" else ModelWireAPI.OPENAI_RESPONSES


def _configured_wires(provider: ProviderEntry) -> set[ModelWireAPI]:
    wires = set()
    if "anthropic" in provider.families:
        wires.add(ModelWireAPI.ANTHROPIC_MESSAGES)
    if "openai" in provider.families:
        wires.add(
            ModelWireAPI.OPENAI_CHAT
            if provider.families["openai"].wire_api == "chat"
            else ModelWireAPI.OPENAI_RESPONSES
        )
    return wires


def _alias(model: str, tiers: dict[str, str]) -> str:
    seen: set[str] = set()
    while model in tiers and tiers[model] != model:
        if model in seen:
            raise _invalid("The configured provider's model aliases contain a cycle.")
        seen.add(model)
        model = tiers[model]
    return model


def _binding_key(config: dict[str, Any], harness: str) -> str:
    canonical = normalize_inference_harness(harness)
    for key in config["inference"]["harnesses"]:
        if normalize_inference_harness(key) == canonical:
            return key
    return "acp"


def _resolve_alias(provider: ProviderEntry, harness: str, model: str) -> str:
    """Resolve across supported families, rejecting conflicting tier definitions."""
    canonical = canonicalize_harness(normalize_inference_harness(harness))
    families = (
        [name for name in ("anthropic", "openai") if name in provider.families]
        if canonical in {"pi", "pi-native", "acp"}
        else [_family(provider, harness)]
    )
    resolved = {
        _alias(model, provider.families[name].models)
        for name in families
        if model in provider.families[name].models
    }
    if len(resolved) > 1:
        raise _invalid(
            f"Model alias {model!r} is ambiguous across provider families. Use an exact model ID."
        )
    return next(iter(resolved), model)


def ambient_gateway_providers(
    host_config: dict[str, Any] | None, model_discovery: dict[str, Any] | None
) -> dict[str, ProviderEntry]:
    """Gateways an unbound target can list through ``sandbox.model_discovery``."""
    raw = host_config or {}
    discovery = model_discovery or {}
    if not discovery:
        return {}
    try:
        if parse_inference_config(raw):
            return {}
        providers = load_providers(raw)
    except (OmnigentError, ValueError):
        # Startup rejects malformed YAML host_config; a programmatic target gets no preview.
        return {}
    return {
        name: entry
        for name, entry in providers.items()
        if isinstance(discovery.get(name), dict) and entry.kind in {"gateway", "key", "local"}
    }


class SandboxInferenceService:
    """Load a static target once, then discover through its saved configuration."""

    def __init__(self, app_state: Any, *, transport: httpx.BaseTransport | None = None) -> None:
        self._state = app_state
        self._transport = transport

    async def _connection(self, owner: str) -> tuple[str, str] | None:
        store = getattr(self._state, "databricks_store", None)
        client = getattr(self._state, "databricks_client", None)
        if store is None or client is None:
            return None
        return await resolve_databricks_token(owner, store=store, client=client)

    async def model_policy(
        self, _provider: str | None, _harness: str, _user_id: str | None, /
    ) -> tuple[HarnessInferenceBinding, list[dict[str, Any]], str] | None:
        """Return caller policy, visible models and the sandbox's Databricks profile."""
        return None

    async def _gateway_snapshot(
        self, provider: str | None, harness: str, user_id: str | None
    ) -> dict[str, Any] | None:
        try:
            async with asyncio.timeout(10):
                resolved = await self.model_policy(provider, harness, user_id)
            if resolved is None:
                return None
            policy, rows, profile = resolved
            approved = policy.model_allowlist or ()
            if len(rows) > _MAX_GATEWAY_MODELS or len(approved) > _MAX_GATEWAY_MODELS:
                raise _invalid(f"Gateway model lists cannot exceed {_MAX_GATEWAY_MODELS} entries.")
            if any(
                not isinstance(value, str) or len(value) > MODEL_OVERRIDE_MAX_LEN
                for value in (profile, policy.provider, policy.default_model or "", *approved)
            ):
                raise _invalid("Invalid gateway policy identifier.")
            available = {}
            for row in rows:
                model = row.get("id") if isinstance(row, dict) else None
                if not isinstance(model, str) or len(model) > MODEL_OVERRIDE_MAX_LEN:
                    continue
                try:
                    if validate_model_override(model) == model:
                        available[model] = row
                except ValueError:
                    continue
        except OmnigentError:
            raise
        except Exception as exc:
            raise _invalid(
                "Could not verify the gateway model policy. Retry the request."
            ) from exc
        allowed = policy.model_allowlist if policy.model_allowlist is not None else available
        ids = [model for model in dict.fromkeys(allowed) if model in available]
        if not ids:
            raise _invalid("No approved models are available for this harness.")
        default = policy.default_model or ids[0]
        if default not in ids:
            raise _invalid("The gateway default model is not available in the approved list.")
        owner = user_id or RESERVED_USER_LOCAL
        target_id = f"sandbox:{provider or 'default'}"
        runtime: dict[str, object] = {
            "model_policy": True,
            "providers": {
                "databricks": {"kind": "databricks", "profile": profile, "default": True}
            },
            "inference": {
                "harnesses": {
                    harness: {
                        "provider": "databricks",
                        "default_model": default,
                        "model_allowlist": ids,
                    }
                }
            },
        }
        try:
            parse_inference_config(runtime)
        except ValueError as exc:
            raise _invalid(str(exc)) from exc
        revision = inference_revision(runtime, {"target_id": target_id, "owner": owner})
        return {
            "version": 1,
            "target_id": target_id,
            "configuration_revision": revision,
            "harness": harness,
            "owner_id": owner,
            "runtime_config": runtime,
            "model_policy": True,
            "catalog": {
                "configured": True,
                "configuration_revision": revision,
                "provider_label": policy.provider,
                "default_model": default,
                "status": "ready",
                "models": [_gateway_option(model, available[model], default) for model in ids],
            },
        }

    async def prepare(
        self,
        provider: str | None,
        harness: str,
        user_id: str | None,
        agent_auth: object = None,
        agent_profile: str | None = None,
    ) -> dict[str, Any] | None:
        """Capture nonsecret launch inputs and verify the selected provider's catalog."""
        deployment = getattr(self._state, "sandbox_config", None)
        if deployment is None:
            return None
        target = deployment.for_provider(provider)
        if target is None:
            offered = ", ".join(deployment.launchable_providers()) or "none"
            raise _invalid(
                f"sandbox provider '{provider}' is not configured "
                f"on this server — available: {offered}"
            )
        raw: dict[str, Any] = copy.deepcopy(target.host_config or {})
        harness = normalize_inference_harness(harness)
        if not parse_inference_config(raw):
            if raw.get("providers"):
                return None
            gateway = await self._gateway_snapshot(target.provider, harness, user_id)
            if gateway is not None and (agent_auth is not None or agent_profile):
                raise _invalid("The agent's credentials conflict with the gateway model policy.")
            return gateway
        discovery = copy.deepcopy(getattr(target, "model_discovery", None) or {})
        try:
            validate_inference_credentials(raw, discovery)
        except ValueError:
            raise _invalid(
                "Inference credentials must use supported api_key_ref references or "
                "auth_command; inline keys are not allowed."
            ) from None
        for discovery_entry in discovery.values():
            if not isinstance(discovery_entry, dict):
                raise _invalid("Model discovery entries must be mappings.")
            _endpoint(discovery_entry.get("base_url"))
        bound = resolve_bound_provider(raw, harness, agent_auth, allow_empty=True)
        owner = user_id or RESERVED_USER_LOCAL
        runtime: dict[str, Any] = {
            "providers": copy.deepcopy(raw.get("providers", {})),
            "inference": copy.deepcopy(raw.get("inference", {})),
        }
        connections: dict[str, str] = {}
        connected_names = [
            name
            for name, entry in load_providers(raw).items()
            if entry.kind == "databricks" and entry.connection == "databricks"
        ]
        connection = None
        if connected_names:
            try:
                connection = await self._connection(owner)
            except Exception:  # noqa: BLE001 - an unrelated connection must not block the chosen gateway
                if bound is not None and bound.name in connected_names:
                    raise _invalid(
                        "Databricks connection is unavailable. Reconnect your account."
                    ) from None
        if bound is not None and bound.kind == "databricks" and bound.connection != "databricks":
            raise _invalid("Sandbox Databricks inference requires connection: databricks.")
        if bound is not None and bound.name in connected_names and connection is None:
            raise _invalid(
                "Connect Databricks before using this harness's Unity Gateway provider."
            )
        if connection is not None:
            _, workspace = connection
            workspace = _endpoint(workspace)
            command = (
                "python3 -m omnigent.host.databricks_credential token --workspace "
                + shlex.quote(workspace)
            )
            for name in connected_names:
                connections[name] = workspace
                runtime["providers"][name] = {
                    "kind": "gateway",
                    "default": raw["providers"][name].get("default", False),
                    "display_name": raw["providers"][name].get("display_name"),
                    "anthropic": {
                        **{
                            key: value
                            for key, value in raw["providers"][name].get("anthropic", {}).items()
                            if key in {"models", "pricing", "context_window", "max_output_tokens"}
                        },
                        "base_url": f"{workspace}/ai-gateway/anthropic",
                        "auth_command": command,
                    },
                    "openai": {
                        **{
                            key: value
                            for key, value in raw["providers"][name].get("openai", {}).items()
                            if key in {"models", "pricing", "context_window", "max_output_tokens"}
                        },
                        "base_url": f"{workspace}/ai-gateway/codex/v1",
                        "auth_command": command,
                        "wire_api": "responses",
                    },
                }
        providers = load_providers(runtime)
        if bound is not None and providers[bound.name].kind not in {"gateway", "key", "local"}:
            raise _invalid(
                "Managed inference requires a gateway, API key, or connected Unity provider."
            )
        for name in providers:
            for family_name in ("anthropic", "openai", "gemini"):
                original_family = raw["providers"][name].get(family_name, {})
                if original_family.get("api_key") is not None:
                    raise _invalid("Keep inference credentials in api_key_ref or auth_command.")
                if original_family.get("base_url") is not None:
                    _endpoint(original_family["base_url"])
            for family in providers[name].families.values():
                _endpoint(family.base_url)
        for saved_harness, saved in runtime["inference"]["harnesses"].items():
            entry = providers[saved["provider"]]
            # An unconnected Unity reference remains unusable, never late-bound.
            if not entry.families:
                continue
            if saved.get("model_allowlist") is not None:
                saved["model_allowlist"] = list(
                    dict.fromkeys(
                        _resolve_alias(entry, saved_harness, model)
                        for model in saved["model_allowlist"]
                    )
                )
            if saved.get("default_model"):
                saved["default_model"] = _resolve_alias(
                    entry, saved_harness, saved["default_model"]
                )
        target_id = f"sandbox:{target.provider or 'default'}"
        snapshot: dict[str, Any] = {
            "version": 1,
            "target_id": target_id,
            "configuration_revision": inference_revision(
                raw,
                {
                    "model_discovery": discovery,
                    "connections": connections,
                    "target_id": target_id,
                    "harness": harness,
                },
            ),
            "harness": harness,
            "owner_id": owner,
            "runtime_config": runtime,
            "model_discovery": discovery,
            "connections": connections,
        }
        preview = await self.catalog(snapshot)
        snapshot["catalog"] = preview
        if preview["status"] == "ready":
            saved_binding = runtime["inference"]["harnesses"][_binding_key(runtime, harness)]
            saved_binding["default_model"] = preview["default_model"]
        return copy.deepcopy(snapshot)

    async def ambient_catalog(
        self, provider: str | None, harness: str, user_id: str | None
    ) -> dict[str, Any] | None:
        """Advisory preview of an unbound target's gateway via server-side discovery.

        No snapshot, revision, or default marker; ``None`` when this harness has
        no discoverable gateway on the target.
        """
        deployment = getattr(self._state, "sandbox_config", None)
        target = deployment.for_provider(provider) if deployment is not None else None
        if target is None:
            return None
        raw: dict[str, Any] = copy.deepcopy(target.host_config or {})
        discovery = copy.deepcopy(getattr(target, "model_discovery", None) or {})
        harness = normalize_inference_harness(harness)
        compatible: list[tuple[ProviderEntry, str]] = []
        for entry in ambient_gateway_providers(raw, discovery).values():
            try:
                _wire(entry, harness)
            except OmnigentError:
                continue
            compatible.append((entry, _family(entry, harness)))
        if not compatible:
            return None
        chosen = next(
            (entry for entry, family in compatible if family in entry.default_families),
            compatible[0][0],
        )
        runtime = {
            "providers": raw.get("providers", {}),
            "inference": {"harnesses": {harness: {"provider": chosen.name}}},
        }
        target_id = f"sandbox:{target.provider or 'default'}"
        result = await self.catalog(
            {
                "configuration_revision": inference_revision(
                    runtime,
                    {"model_discovery": discovery, "target_id": target_id, "harness": harness},
                ),
                "harness": harness,
                "owner_id": user_id or RESERVED_USER_LOCAL,
                "runtime_config": runtime,
                "model_discovery": discovery,
                "connections": {},
            }
        )
        for row in result["models"]:
            row["isDefault"] = False
        if result["status"] == "empty":
            result["error"] = "The gateway lists no usable models for this harness."
        result.update(configured=False, configuration_revision=None, default_model=None)
        return result

    def _gateway_models(
        self, snapshot: dict[str, Any], provider: ProviderEntry
    ) -> tuple[ModelEntry, ...]:
        discovery = snapshot.get("model_discovery", {}).get(provider.name)
        if not isinstance(discovery, dict):
            raise _invalid(
                f"Configure sandbox.model_discovery.{provider.name} "
                "for server-side model discovery."
            )
        base_url = _endpoint(discovery.get("base_url"))
        secret_ref = discovery.get("api_key_ref")
        family = discovery.get("family", "openai")
        descriptor = ResolvedModelProvider(
            kind="key" if family == "anthropic" else "gateway",
            family=family,
            base_url=base_url,
            api_key=resolve_secret(secret_ref) if secret_ref else None,
            auth_command=discovery.get("auth_command"),
            detail=f"sandbox:{snapshot['configuration_revision']}:{snapshot['owner_id']}:{provider.name}",
        )
        listing = model_catalog._listing_for_provider(descriptor, transport=self._transport)
        if not listing.verified:
            raise _invalid(
                "Model discovery is unavailable. Check the gateway and discovery credential."
            )
        return listing.models

    def _static_catalog(
        self,
        result: dict[str, Any],
        binding: HarnessInferenceBinding,
        provider: ProviderEntry,
    ) -> dict[str, Any]:
        """Serve the operator's curated list when no server discovery is configured.

        Trusts ``model_allowlist`` instead of listing the gateway: no server-side
        credential is resolved and no public catalog is consulted. Availability
        errors surface when the harness uses the selected model.
        """
        if binding.model_allowlist is None:
            result["error"] = (
                "Configure sandbox.model_discovery for this provider "
                "or a model_allowlist for this harness."
            )
            return result
        ids = list(binding.model_allowlist)
        if not ids:
            result.update(status="empty", error="No models are permitted for this harness.")
            return result
        default = binding.default_model or ids[0]
        if default not in ids:
            raise _invalid("The configured default model is not in the harness model list.")
        source = {"kind": provider.kind, "label": result["provider_label"], "name": provider.name}
        result.update(
            status="ready",
            default_model=default,
            models=[
                {
                    "id": model,
                    "model": model,
                    "displayName": model,
                    "isDefault": model == default,
                    "source": source,
                }
                for model in ids
            ],
        )
        return result

    async def catalog(self, snapshot: dict[str, Any]) -> dict[str, Any]:
        """Recheck saved owner/endpoint/model policy without reading the latest target."""
        if snapshot.get("model_policy"):
            return copy.deepcopy(snapshot["catalog"])
        result: dict[str, Any] = {
            "models": [],
            "configured": True,
            "configuration_revision": snapshot["configuration_revision"],
            "provider_label": None,
            "default_model": None,
            "status": "unavailable",
        }
        try:
            config = snapshot["runtime_config"]
            harness = snapshot["harness"]
            binding = binding_for_harness(config, harness)
            if binding is None:
                result.update(configured=False, status="unconfigured")
                return result
            provider = load_providers(config)[binding.provider]
            workspace = snapshot.get("connections", {}).get(provider.name)
            result["provider_label"] = config["providers"][provider.name].get("display_name") or (
                "Unity Gateway" if workspace else provider.display_name or provider.name
            )
            result["default_model"] = binding.default_model
            _wire(provider, harness)
            if not workspace and not isinstance(
                snapshot.get("model_discovery", {}).get(provider.name), dict
            ):
                return self._static_catalog(result, binding, provider)
            if workspace:
                connection = await self._connection(snapshot["owner_id"])
                if connection is None:
                    raise _invalid("The session owner's Databricks connection is unavailable.")
                token, current_workspace = connection
                if _endpoint(current_workspace) != workspace:
                    raise _invalid(
                        "The Databricks workspace changed. "
                        "Restore the session's original connection."
                    )
                entries = await asyncio.to_thread(
                    model_catalog.fetch_databricks_model_service_entries,
                    workspace,
                    token,
                    transport=self._transport,
                )
            else:
                entries = await asyncio.to_thread(self._gateway_models, snapshot, provider)
            available = {
                entry.id: entry
                for entry in entries
                if (
                    not entry.metadata.wire_apis
                    or (
                        bool(_configured_wires(provider) & entry.metadata.wire_apis)
                        if canonicalize_harness(normalize_inference_harness(harness)) == "acp"
                        else _wire(provider, harness, entry.id) in entry.metadata.wire_apis
                    )
                )
                and entry.metadata.supports(ModelCapability.TOOL_USE) is not False
            }
            ids = (
                list(available)
                if binding.model_allowlist is None
                else [model for model in binding.model_allowlist if model in available]
            )
            if not ids:
                result.update(
                    status="empty",
                    error="No usable models match this harness's configured model list.",
                )
                return result
            default = binding.default_model
            if default is not None and default not in ids:
                raise _invalid("The configured default model is unavailable for this harness.")
            if default is None:
                family = provider.families[_family(provider, harness)]
                candidate = (
                    _alias(family.default_model, family.models) if family.default_model else None
                )
                default = candidate if candidate in ids else ids[0]
            source = {
                "kind": "databricks" if workspace else provider.kind,
                "label": result["provider_label"],
                "name": provider.name,
            }
            rows = []
            effort_order = {
                name: i
                for i, name in enumerate(
                    ("none", "minimal", "low", "medium", "high", "xhigh", "max")
                )
            }
            for model in ids:
                row: dict[str, Any] = {
                    "id": model,
                    "model": model,
                    "displayName": model,
                    "isDefault": model == default,
                    "source": source,
                }
                reasoning = available[model].metadata.reasoning
                if reasoning and reasoning.efforts:
                    row["supportedReasoningEfforts"] = [
                        {"reasoningEffort": effort}
                        for effort in sorted(
                            reasoning.efforts, key=lambda e: (effort_order.get(e, 99), e)
                        )
                    ]
                rows.append(row)
            result.update(status="ready", models=rows, default_model=default)
        except OmnigentError as exc:
            result["error"] = exc.message
        except Exception:  # noqa: BLE001 - discovery failures expose no credential or upstream body
            result["error"] = (
                "Model discovery is unavailable. Check the provider connection and catalog access."
            )
        return result

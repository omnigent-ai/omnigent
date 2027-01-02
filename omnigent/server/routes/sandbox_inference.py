"""Managed-sandbox model previews and saved session-policy validation."""

from __future__ import annotations

import asyncio
import copy
import logging
from typing import Any

from fastapi import APIRouter, HTTPException, Request, Response

from omnigent.entities import Conversation
from omnigent.errors import ErrorCode, OmnigentError
from omnigent.inference_config import (
    binding_for_harness,
    normalize_inference_harness,
    parse_inference_config,
    resolve_bound_provider,
)
from omnigent.server.auth import AuthProvider
from omnigent.server.managed_hosts import NoReachableModels
from omnigent.server.routes._auth_helpers import require_user
from omnigent.server.routes._session_create_validation import validate_session_agent

_logger = logging.getLogger(__name__)
_DEFAULT_MODEL_OPTIONS_TIMEOUT_S = 10.0
# The provider's reason reaches the browser verbatim; keep it to a sentence.
_NO_REACHABLE_MODELS_REASON_MAX_CHARS = 300


def inference_service(request: Request) -> Any:
    """Use the service owned by this server's application state."""
    from omnigent.server.inference_catalog import SandboxInferenceService

    service = getattr(request.app.state, "inference_catalog", None)
    if service is None:
        service = SandboxInferenceService(request.app.state)
        request.app.state.inference_catalog = service
    return service


def actual_harness(spec: Any, override: str | None = None) -> str:
    """Preserve ACP slugs and native identities when selecting a profile binding."""
    declared = spec.executor.config.get("harness") or spec.executor.type
    if override == "acp" and declared.startswith("acp:"):
        return declared
    return normalize_inference_harness(override or declared)


def configured_snapshot(snapshot: dict[str, Any] | None) -> bool:
    """Whether the session's own harness has an inference binding."""
    return (
        snapshot is not None
        and binding_for_harness(snapshot["runtime_config"], snapshot["harness"]) is not None
    )


def managed_inference_configured(request: Request, provider: str | None) -> bool:
    """Whether a managed target requires an identifiable harness before creation."""
    deployment = getattr(request.app.state, "sandbox_config", None)
    target = deployment.for_provider(provider) if deployment is not None else None
    return bool(target and parse_inference_config(target.host_config or {}))


def selected_catalog_model(catalog: dict[str, Any], model: str | None) -> str:
    """Reject unavailable selections before persistence or prompt dispatch."""
    if catalog.get("status") != "ready":
        raise OmnigentError(
            catalog.get("error") or "No available models match this harness's configuration",
            code=ErrorCode.INVALID_INPUT,
        )
    selected = model or catalog.get("default_model")
    if not selected or selected not in {row["id"] for row in catalog["models"]}:
        raise OmnigentError(
            f"Model {selected!r} is not available in this session's configured model list",
            code=ErrorCode.INVALID_INPUT,
        )
    return selected


async def prepare_create_inference(
    request: Request,
    body: Any,
    spec: Any,
    user_id: str | None,
    conversation_store: Any,
    *,
    parent: Conversation | None = None,
    harness_override: str | None = None,
    model_override: str | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Capture the accepted configuration before a session or sandbox exists."""
    harness = actual_harness(spec, harness_override)
    if (
        harness == "auto"
        and body.host_type == "managed"
        and managed_inference_configured(request, body.sandbox_provider)
    ):
        raise OmnigentError(
            "Choose a harness to use this sandbox's configured inference providers",
            code=ErrorCode.INVALID_INPUT,
        )
    snapshot = None
    if body.parent_session_id:
        if parent is None or parent.id != body.parent_session_id:
            parent = await asyncio.to_thread(
                conversation_store.get_conversation, body.parent_session_id
            )
        if parent is not None and parent.inference_snapshot is not None:
            snapshot = copy.deepcopy(parent.inference_snapshot)
            if snapshot.get("model_policy") and snapshot["harness"] != harness:
                raise OmnigentError(
                    "Choose the parent's harness to use its approved models.",
                    code=ErrorCode.INVALID_INPUT,
                )
            snapshot["harness"] = harness
    profile = spec.executor.profile or spec.executor.config.get("profile")
    if snapshot is None and body.host_type == "managed":
        snapshot = await inference_service(request).prepare(
            body.sandbox_provider,
            harness,
            user_id,
            agent_auth=spec.executor.auth,
            agent_profile=profile,
        )
        revision = body.inference_configuration_revision
        if revision is not None and (
            snapshot is None or revision != snapshot["configuration_revision"]
        ):
            raise HTTPException(
                status_code=409,
                detail={
                    "code": "inference_configuration_changed",
                    "message": "Harness configuration changed. Refresh the model choices.",
                },
            )
    if snapshot is not None and harness == "auto":
        raise OmnigentError(
            "Choose a harness to use the parent session's saved inference providers",
            code=ErrorCode.INVALID_INPUT,
        )
    if not configured_snapshot(snapshot):
        return snapshot, model_override
    assert snapshot is not None
    if snapshot.get("model_policy"):
        if spec.executor.auth is not None or profile:
            raise OmnigentError(
                "The agent's credentials conflict with the gateway model policy.",
                code=ErrorCode.INVALID_INPUT,
            )
        if (
            getattr(body, "harness_override", None) == "auto"
            or getattr(body, "subagent_routing_override", None) == "on"
        ):
            raise OmnigentError(
                "Use the sandbox gateway without automatic routing for approved models.",
                code=ErrorCode.INVALID_INPUT,
            )
    resolve_bound_provider(snapshot["runtime_config"], harness, spec.executor.auth)
    if spec.executor.profile:
        raise OmnigentError(
            "The agent's Databricks profile conflicts with the configured harness provider",
            code=ErrorCode.INVALID_INPUT,
        )
    if getattr(body, "cost_control_mode_override", None) == "on" or harness_override == "auto":
        raise OmnigentError(
            "Automatic provider routing is unavailable for a bound inference profile",
            code=ErrorCode.INVALID_INPUT,
        )
    catalog = await inference_service(request).catalog(snapshot)
    snapshot["catalog"] = catalog
    selected = selected_catalog_model(catalog, model_override)
    return snapshot, selected


async def validate_saved_selection(
    request: Request, conversation: Conversation, model: str | None
) -> str | None:
    """Recheck availability using saved provider/credential identity, never current defaults."""
    snapshot = conversation.inference_snapshot
    if not configured_snapshot(snapshot):
        return model
    catalog = await inference_service(request).catalog(snapshot)
    return selected_catalog_model(catalog, model)


def create_sandbox_inference_router(
    *,
    agent_store: Any,
    agent_cache: Any,
    conversation_store: Any,
    permission_store: Any,
    auth_provider: AuthProvider | None,
) -> APIRouter:
    """Expose authenticated previews without provisioning a host."""
    router = APIRouter()

    @router.get("/sandbox-providers/{provider}/harnesses/{harness}/model-options")
    async def model_options(
        request: Request,
        response: Response,
        provider: str,
        harness: str,
        agent_id: str | None = None,
    ) -> dict[str, Any]:
        user_id = require_user(request, auth_provider)
        response.headers["Cache-Control"] = "private, no-store"
        auth = None
        spec = None
        if agent_id is not None:
            # Clients read a missing agent's 404 from ``detail``; keep that shape.
            if await asyncio.to_thread(agent_store.get, agent_id) is None:
                raise HTTPException(status_code=404, detail="Agent not found")
            # The same check as binding the agent: its owner, or READ on any
            # session that shares the agent row.
            agent = await validate_session_agent(
                user_id=user_id,
                agent_id=agent_id,
                agent_store=agent_store,
                permission_store=permission_store,
                conversation_store=conversation_store,
            )
            spec = (
                await asyncio.to_thread(
                    agent_cache.load,
                    agent.id,
                    agent.bundle_location,
                    expand_env=agent.operator_authored,
                )
            ).spec
            harness = actual_harness(spec, harness)
            auth = spec.executor.auth
        try:
            snapshot = await inference_service(request).prepare(
                provider,
                harness,
                user_id,
                agent_auth=auth,
                agent_profile=(spec.executor.profile or spec.executor.config.get("profile"))
                if spec is not None
                else None,
            )
            if snapshot is not None:
                return snapshot["catalog"]
        except (OmnigentError, ValueError) as exc:
            return {
                "configured": True,
                "models": [],
                "configuration_revision": None,
                "provider_label": None,
                "default_model": None,
                "status": "unavailable",
                "error": exc.message
                if isinstance(exc, OmnigentError)
                else "Invalid inference configuration",
            }
        result: dict[str, Any] = {
            "configured": False,
            "models": [],
            "configuration_revision": None,
            "provider_label": None,
            "default_model": None,
            "status": "unconfigured",
        }
        deployment = getattr(request.app.state, "sandbox_config", None)
        target = deployment.for_provider(provider) if deployment is not None else None
        # An agent's own provider takes precedence over the sandbox's default catalog.
        if target is None or not target.managed_launch_supported or auth is not None:
            return result
        if spec is not None and (spec.executor.config.get("profile") or spec.executor.profile):
            return result
        ambient = await inference_service(request).ambient_catalog(provider, harness, user_id)
        if ambient is not None:
            return ambient
        if target.default_model_options is not None:
            result["provider_label"] = "AI Gateway"
            try:
                rows = await asyncio.wait_for(
                    target.default_model_options(harness, user_id),
                    timeout=_DEFAULT_MODEL_OPTIONS_TIMEOUT_S,
                )
                if not all(isinstance(row.get("id"), str) and row["id"] for row in rows):
                    raise ValueError("default_model_options rows must carry a model id")
                # Advisory rows never carry a default marker; Default stays a separate row.
                models = [{**row, "isDefault": False} for row in rows]
                result.update(models=models, status="ready" if models else "empty")
                if not models:
                    result["error"] = "The gateway lists no usable models for this harness."
            except NoReachableModels as exc:
                reason = exc.args[0] if len(exc.args) == 1 and isinstance(exc.args[0], str) else ""
                reason = reason.strip()[:_NO_REACHABLE_MODELS_REASON_MAX_CHARS]
                _logger.info(
                    "Sandbox provider reports no reachable models for %s/%s: %s",
                    provider,
                    harness,
                    reason or "(no reason)",
                )
                result["status"] = "unsupported"
                if reason:
                    result["error"] = reason
            except Exception:  # optional preview must not block a default launch
                _logger.warning(
                    "AI Gateway model preview failed for %s/%s", provider, harness, exc_info=True
                )
                result.update(
                    status="unavailable",
                    error="Could not load AI Gateway models. You can use Default.",
                )
        return result

    return router

"""Inactive helper placement advice; never authorization, reservation or enforcement.

The session-plane caller supplies trusted validation and isolation evidence for
the exact request. Revalidate with fresh evidence at use; a plan proves nothing.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal

from omnigent.inner.os_env_serialization import encode_sandbox_spec
from omnigent.inner.sandbox import HarnessSandboxValidationError

if TYPE_CHECKING:
    from omnigent.inner.datamodel import OSEnvSandboxSpec
    from omnigent.onboarding.sandboxes.types import SandboxCapabilities


@dataclass(frozen=True)
class HelperPlacementBinding:
    """Opaque identities; scope_id names the exact, immutable requested scope.

    Equality never interprets or grants permissions.
    """

    job_id: str
    scope_id: str
    authority_id: str
    authority_generation: str
    launch_id: str
    launch_generation: str
    harness: str
    workload: Literal["lightweight", "heavy_build"]


@dataclass(frozen=True)
class HelperPlacementRequest:
    """Caller-built request; capture its fingerprint when validating its mutable spec."""

    binding: HelperPlacementBinding
    sandbox: OSEnvSandboxSpec
    capabilities: SandboxCapabilities

    @property
    def sandbox_fingerprint(self) -> str:
        """Bind all requested sandbox fields without retaining a spec in the plan."""
        encoded = json.dumps(encode_sandbox_spec(self.sandbox), sort_keys=True, allow_nan=False)
        return hashlib.sha256(encoded.encode()).hexdigest()


@dataclass(frozen=True)
class HelperPlacementEvidence:
    """Trusted observations, bound to prior validation; defaults prove no isolation.

    A successful validation is insufficient to prove runtime enforcement. Expiry
    bounds all observations, including authority, launch and capacity. Grants
    come from the existing authority decision, never from a placement plan.
    """

    binding: HelperPlacementBinding
    sandbox_fingerprint: str
    host_id: str
    parent_host_id: str
    observed_at: float
    expires_at: float
    validation_succeeded: bool = False
    validation_reason: str | None = None
    capacity_available: bool = False
    private_workspace: bool = False
    separate_process: bool = False
    os_network_enforced: bool = False
    isolated_credentials: bool = False
    protected_relay: bool = False
    harness_sandbox_enforced: bool = False
    fresh_job_host: bool = False


@dataclass(frozen=True)
class HelperPlacementDecision:
    """Data only; pass as previous_plan to explicitly revalidate before use."""

    binding: HelperPlacementBinding
    sandbox_fingerprint: str
    host_id: str
    parent_host_id: str
    placement: Literal["parent_host", "fresh_job_host"]
    expires_at: float


def plan_helper_placement(
    request: HelperPlacementRequest,
    evidence: HelperPlacementEvidence | None,
    *,
    now: float,
    previous_plan: HelperPlacementDecision | None = None,
) -> HelperPlacementDecision:
    """Select only the requested tier, or refuse without fallback or side effects.

    Time and current evidence come from the caller. This neither invokes sandbox
    validation nor reads activation switches. Revalidation also rejects a plan
    from another job, scope, authority, launch, policy, host or validity window.
    """
    binding = request.binding
    if not all(
        isinstance(value, str) and value.strip()
        for value in (
            binding.job_id,
            binding.scope_id,
            binding.authority_id,
            binding.authority_generation,
            binding.launch_id,
            binding.launch_generation,
            binding.harness,
        )
    ) or binding.workload not in ("lightweight", "heavy_build"):
        raise ValueError("Missing or unsupported placement identity")
    fingerprint = request.sandbox_fingerprint
    if (
        not isinstance(evidence, HelperPlacementEvidence)
        or evidence.binding != binding
        or evidence.sandbox_fingerprint != fingerprint
    ):
        raise ValueError("Missing or mismatched placement evidence")
    if not (
        all(math.isfinite(value) for value in (now, evidence.observed_at, evidence.expires_at))
        and evidence.observed_at <= now < evidence.expires_at
    ):
        raise ValueError("Stale or expired placement evidence")
    if evidence.validation_succeeded is not True or evidence.validation_reason is not None:
        raise HarnessSandboxValidationError(
            "Prior sandbox validation did not succeed",
            reason=evidence.validation_reason or "invalid",
        )
    if (
        request.sandbox.type not in ("linux_bwrap", "darwin_seatbelt")
        or evidence.harness_sandbox_enforced is not True
    ):
        raise HarnessSandboxValidationError("Sandbox enforcement is unproven", reason="sandbox")
    if not all(
        value is True
        for value in (
            evidence.private_workspace,
            evidence.separate_process,
            evidence.os_network_enforced,
            evidence.isolated_credentials,
            evidence.protected_relay,
        )
    ):
        raise ValueError("Helper isolation is unproven")
    if evidence.capacity_available is not True:
        raise ValueError("Helper capacity is unavailable")
    if not evidence.host_id.strip() or not evidence.parent_host_id.strip():
        raise ValueError("Missing placement host identity")
    capabilities = request.capabilities
    if binding.workload == "lightweight":
        if (
            evidence.host_id != evidence.parent_host_id
            or evidence.fresh_job_host is not False
            or capabilities.streaming_exec is not True
        ):
            raise ValueError("Parent host placement is unsupported or conflicting")
        placement: Literal["parent_host", "fresh_job_host"] = "parent_host"
    else:
        if (
            evidence.host_id == evidence.parent_host_id
            or evidence.fresh_job_host is not True
            or capabilities.managed_launch is not True
            or capabilities.programmatic_terminate is not True
        ):
            raise ValueError("Fresh job host placement is unsupported or conflicting")
        placement = "fresh_job_host"
    decision = HelperPlacementDecision(
        binding,
        fingerprint,
        evidence.host_id,
        evidence.parent_host_id,
        placement,
        evidence.expires_at,
    )
    if previous_plan is not None and previous_plan != decision:
        raise ValueError("Previous plan no longer matches current placement evidence")
    return decision

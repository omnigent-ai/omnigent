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

from omnigent.inner.datamodel import HostWritePathSpec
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
    capabilities: SandboxCapabilities | None

    @property
    def sandbox_fingerprint(self) -> str:
        """Bind all requested sandbox fields without retaining a spec in the plan."""
        # Transport encoding omits the host marker used by runtime grant filtering.
        policy = {
            "sandbox": encode_sandbox_spec(self.sandbox),
            "write_grants": [
                {
                    "path": grant.path,
                    "copy_on_write": grant.copy_on_write,
                    "host_added": isinstance(grant, HostWritePathSpec),
                }
                for grant in self.sandbox.write_path_specs
            ],
        }
        encoded = json.dumps(policy, sort_keys=True, separators=(",", ":"), allow_nan=False)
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
    Explicit placement refusals use placement_* reasons; sandbox reasons retain
    the shared validation vocabulary. Malformed caller inputs still need validation.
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
        raise HarnessSandboxValidationError(
            "Missing or unsupported placement identity", reason="placement_identity"
        )
    fingerprint = request.sandbox_fingerprint
    if (
        not isinstance(evidence, HelperPlacementEvidence)
        or evidence.binding != binding
        or evidence.sandbox_fingerprint != fingerprint
    ):
        raise HarnessSandboxValidationError(
            "Missing or mismatched placement evidence", reason="placement_evidence"
        )
    if not (
        all(math.isfinite(value) for value in (now, evidence.observed_at, evidence.expires_at))
        and evidence.observed_at <= now < evidence.expires_at
    ):
        raise HarnessSandboxValidationError(
            "Stale or expired placement evidence", reason="placement_expiry"
        )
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
        raise HarnessSandboxValidationError(
            "Helper isolation is unproven", reason="placement_isolation"
        )
    if evidence.capacity_available is not True:
        raise HarnessSandboxValidationError(
            "Helper capacity is unavailable", reason="placement_capacity"
        )
    if not evidence.host_id.strip() or not evidence.parent_host_id.strip():
        raise HarnessSandboxValidationError(
            "Missing placement host identity", reason="placement_host"
        )
    capabilities = request.capabilities
    if capabilities is None:
        raise HarnessSandboxValidationError(
            "Missing sandbox capabilities", reason="placement_capabilities"
        )
    supported = (
        capabilities.streaming_exec is True
        if binding.workload == "lightweight"
        else capabilities.managed_launch is True and capabilities.programmatic_terminate is True
    )
    if not supported:
        raise HarnessSandboxValidationError(
            "Required placement capabilities are unavailable", reason="placement_capabilities"
        )
    if binding.workload == "lightweight":
        if evidence.host_id != evidence.parent_host_id or evidence.fresh_job_host is not False:
            raise HarnessSandboxValidationError(
                "Parent host placement is conflicting", reason="placement_conflict"
            )
        placement: Literal["parent_host", "fresh_job_host"] = "parent_host"
    else:
        if evidence.host_id == evidence.parent_host_id or evidence.fresh_job_host is not True:
            raise HarnessSandboxValidationError(
                "Fresh job host placement is conflicting", reason="placement_conflict"
            )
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
        raise HarnessSandboxValidationError(
            "Previous plan no longer matches current placement evidence", reason="placement_plan"
        )
    return decision

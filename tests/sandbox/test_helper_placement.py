"""Pure placement decisions require exact, current evidence, never a prior plan."""

from dataclasses import FrozenInstanceError, replace
from typing import Literal

import pytest

from omnigent.inner.datamodel import HostWritePathSpec, OSEnvSandboxSpec, WritePathSpec
from omnigent.inner.os_env_serialization import encode_sandbox_spec
from omnigent.inner.sandbox import HarnessSandboxValidationError
from omnigent.onboarding.sandboxes.types import SandboxCapabilities
from omnigent.sandbox.helper_placement import (
    HelperPlacementBinding,
    HelperPlacementDecision,
    HelperPlacementEvidence,
    HelperPlacementRequest,
    plan_helper_placement,
)


def _inputs(
    workload: Literal["lightweight", "heavy_build"] = "lightweight",
) -> tuple[HelperPlacementRequest, HelperPlacementEvidence]:
    request = HelperPlacementRequest(
        binding=HelperPlacementBinding(
            job_id="job-analysis" if workload == "lightweight" else "job-build",
            scope_id="scope-repository-read"
            if workload == "lightweight"
            else "scope-private-build",
            authority_id="authority-owner",
            authority_generation="account-generation-a",
            launch_id="launch-analysis" if workload == "lightweight" else "launch-build",
            launch_generation="launch-generation-a",
            harness="claude-sdk",
            workload=workload,
        ),
        sandbox=OSEnvSandboxSpec(
            type="linux_bwrap",
            read_paths=["/workspace/source"],
            write_paths=["/workspace/private"],
            allow_network=False,
            cwd_hidden_scan_overflow="error",
        ),
        capabilities=SandboxCapabilities(
            streaming_exec=True, managed_launch=True, programmatic_terminate=True
        ),
        working_directory="/workspace/private",
        home_directory="/home/worker",
    )
    evidence = HelperPlacementEvidence(
        binding=request.binding,
        sandbox_fingerprint=request.sandbox_fingerprint,
        host_id="host-parent" if workload == "lightweight" else "host-build",
        parent_host_id="host-parent",
        observed_at=100,
        expires_at=120,
        validation_succeeded=True,
        capacity_available=True,
        private_workspace=True,
        separate_process=True,
        os_network_enforced=True,
        isolated_credentials=True,
        protected_relay=True,
        harness_sandbox_enforced=True,
        fresh_job_host=workload == "heavy_build",
    )
    return request, evidence


@pytest.mark.parametrize(
    ("workload", "placement", "host"),
    [
        ("lightweight", "parent_host", "host-parent"),
        ("heavy_build", "fresh_job_host", "host-build"),
    ],
)
def test_placement_and_revalidation(workload, placement, host) -> None:
    request, evidence = _inputs(workload)
    plan = plan_helper_placement(request, evidence, now=105)
    assert plan == HelperPlacementDecision(
        request.binding, request.sandbox_fingerprint, host, "host-parent", placement, 120
    )
    assert plan_helper_placement(request, evidence, now=119, previous_plan=plan) == plan
    with pytest.raises(FrozenInstanceError):
        plan.host_id = "host-other"
    with pytest.raises(FrozenInstanceError):
        plan.binding.scope_id = "scope-other"


@pytest.mark.parametrize(
    ("grant", "root"),
    [(".", "working_directory"), ("data", "working_directory"), ("~/x", "home_directory")],
)
@pytest.mark.parametrize("comparison", ["matching", "stale-evidence", "prior-plan"])
def test_grant_root_binding(grant: str, root: str, comparison: str) -> None:
    request, evidence = _inputs()
    request = replace(request, sandbox=replace(request.sandbox, write_paths=[grant]))
    evidence = replace(evidence, sandbox_fingerprint=request.sandbox_fingerprint)
    plan = plan_helper_placement(request, evidence, now=105)
    if comparison == "matching":
        assert plan_helper_placement(request, evidence, now=106, previous_plan=plan) == plan
        return
    changed_root = "/workspace/other" if root == "working_directory" else "/home/other"
    request = replace(request, **{root: changed_root})
    if comparison == "prior-plan":
        evidence = replace(evidence, sandbox_fingerprint=request.sandbox_fingerprint)
    with pytest.raises(HarnessSandboxValidationError) as refusal:
        plan_helper_placement(
            request, evidence, now=106, previous_plan=plan if comparison == "prior-plan" else None
        )
    assert refusal.value.reason == (
        "placement_plan" if comparison == "prior-plan" else "placement_evidence"
    )


@pytest.mark.parametrize("refresh_evidence", [False, True], ids=["stale-evidence", "prior-plan"])
def test_write_grant_provenance(refresh_evidence: bool) -> None:
    request, evidence = _inputs()
    directory = "/workspace/private"
    original = replace(
        request.sandbox,
        write_paths=[WritePathSpec(directory, copy_on_write=True), HostWritePathSpec(directory)],
    )
    request = replace(request, sandbox=original)
    evidence = replace(evidence, sandbox_fingerprint=request.sandbox_fingerprint)
    plan = plan_helper_placement(request, evidence, now=105)
    changed = replace(
        original,
        write_paths=[HostWritePathSpec(directory, copy_on_write=True), WritePathSpec(directory)],
    )
    # Transport fields match; runtime distinguishes host-added and authored grants.
    assert encode_sandbox_spec(original) == encode_sandbox_spec(changed)
    request = replace(request, sandbox=changed)
    if refresh_evidence:
        evidence = replace(evidence, sandbox_fingerprint=request.sandbox_fingerprint)
    with pytest.raises(HarnessSandboxValidationError) as refusal:
        plan_helper_placement(
            request, evidence, now=106, previous_plan=plan if refresh_evidence else None
        )
    assert refusal.value.reason == ("placement_plan" if refresh_evidence else "placement_evidence")


@pytest.mark.parametrize(
    "case",
    [
        "missing-evidence",
        "job_id",
        "scope_id",
        "authority_id",
        "authority_generation",
        "launch_id",
        "launch_generation",
        "harness",
        "workload",
        "missing-identity",
        "unknown-workload",
        "changed-policy",
        "changed-policy-plan",
        "unsupported-backend",
        "expired",
        "future",
        "nonfinite-expiry",
        "validation-missing",
        "validation-refused",
        "validation-conflict",
        "native-unenforced",
        "private_workspace",
        "separate_process",
        "os_network_enforced",
        "isolated_credentials",
        "protected_relay",
        "capacity_available",
        "missing-host",
        "missing-parent-host",
        "missing-capabilities",
        "root-working-directory",
        "root-home-directory",
        "root-relative",
        "root-noncanonical",
        "root-parent",
        "root-invalid",
        "root-nul",
        "root-double-slash",
        "ambiguous-read_paths",
        "ambiguous-write_paths",
        "ambiguous-write_files",
        "ambiguous-mask_paths",
        "ambiguous-host_write_paths",
        "parent-grant",
        "wrong-parent",
        "lightweight-fresh-conflict",
        "unsupported-parent",
        "build-reuses-parent",
        "build-not-fresh",
        "unsupported-build",
        "build-no-cleanup",
        "cross-job-plan",
        "changed-scope-plan",
        "changed-authority-plan",
        "replaced-launch-plan",
        "replaced-host-plan",
        "build-replaced-parent-plan",
        "expired-plan",
        "plan-is-not-evidence",
        "lost-isolation-plan",
    ],
)
def test_placement_refusals(case: str) -> None:
    request, evidence = _inputs(
        "heavy_build"
        if case.startswith("build-")
        or case in {"unsupported-build", "missing-host", "missing-parent-host", "unknown-workload"}
        else "lightweight"
    )
    now = 105.0
    previous = None
    reason = "placement_evidence"
    if case == "missing-evidence":
        evidence = None
    elif case in HelperPlacementBinding.__dataclass_fields__:
        evidence = replace(evidence, binding=replace(evidence.binding, **{case: "other"}))
    elif case == "missing-identity":
        request = replace(request, binding=replace(request.binding, job_id=""))
        evidence = replace(evidence, binding=request.binding)
        reason = "placement_identity"
    elif case == "unknown-workload":
        request = replace(request, binding=replace(request.binding, workload="unknown"))
        evidence = replace(evidence, binding=request.binding)
        reason = "placement_identity"
    elif case in {"changed-policy", "unsupported-backend"}:
        if case == "changed-policy":
            assert request.sandbox.write_paths is not None
            request.sandbox.write_paths.append("/workspace/other")
        else:
            request.sandbox.type = "none"
            evidence = replace(evidence, sandbox_fingerprint=request.sandbox_fingerprint)
            reason = "sandbox"
    elif case in {"expired", "future", "nonfinite-expiry"}:
        reason = "placement_expiry"
        if case == "nonfinite-expiry":
            evidence = replace(evidence, expires_at=float("inf"))
        else:
            now = {"expired": 120, "future": 99}[case]
    elif case.startswith("validation-"):
        reason = "credential_proxy" if case != "validation-missing" else "invalid"
        evidence = replace(
            evidence,
            validation_succeeded=case == "validation-conflict",
            validation_reason=None if case == "validation-missing" else reason,
        )
        if case == "validation-refused":
            request = replace(request, binding=replace(request.binding, harness="codex-native"))
            evidence = replace(evidence, binding=request.binding, validation_reason="sandbox")
            reason = "sandbox"
    elif case == "native-unenforced":
        request = replace(request, binding=replace(request.binding, harness="codex-native"))
        evidence = replace(
            evidence,
            binding=request.binding,
            harness_sandbox_enforced=False,
        )
        reason = "sandbox"
    elif case in {
        "private_workspace",
        "separate_process",
        "os_network_enforced",
        "isolated_credentials",
        "protected_relay",
        "capacity_available",
    }:
        evidence = replace(evidence, **{case: False})
        reason = "placement_capacity" if case == "capacity_available" else "placement_isolation"
    elif case in {"missing-host", "missing-parent-host"}:
        evidence = replace(
            evidence, **{"host_id" if case == "missing-host" else "parent_host_id": ""}
        )
        reason = "placement_host"
    elif case == "missing-capabilities":
        request = replace(request, capabilities=None)
        reason = "placement_capabilities"
    elif case.startswith("root-"):
        field, value = {
            "root-working-directory": ("working_directory", None),
            "root-home-directory": ("home_directory", None),
            "root-relative": ("working_directory", "workspace/private"),
            "root-noncanonical": ("home_directory", "/home/./worker"),
            "root-parent": ("home_directory", "/home/../worker"),
            "root-invalid": ("home_directory", 123),
            "root-nul": ("working_directory", "/workspace/\0private"),
            "root-double-slash": ("working_directory", "//workspace/private"),
        }[case]
        request = replace(request, **{field: value})
        reason = "cwd_unavailable" if field == "working_directory" else "decode"
    elif case.startswith("ambiguous-") or case == "parent-grant":
        field = case.removeprefix("ambiguous-") if case != "parent-grant" else "write_paths"
        grant = "~other/x" if case != "parent-grant" else "data/../x"
        request = replace(request, sandbox=replace(request.sandbox, **{field: [grant]}))
        reason = "decode"
    elif case in {"wrong-parent", "build-reuses-parent"}:
        evidence = replace(
            evidence, parent_host_id="host-other" if case == "wrong-parent" else evidence.host_id
        )
        reason = "placement_conflict"
    elif case in {"lightweight-fresh-conflict", "build-not-fresh"}:
        evidence = replace(evidence, fresh_job_host=case == "lightweight-fresh-conflict")
        reason = "placement_conflict"
    elif case in {"unsupported-parent", "unsupported-build", "build-no-cleanup"}:
        capability = {
            "unsupported-parent": "streaming_exec",
            "unsupported-build": "managed_launch",
            "build-no-cleanup": "programmatic_terminate",
        }[case]
        request = replace(
            request, capabilities=replace(request.capabilities, **{capability: False})
        )
        reason = "placement_capabilities"
    elif case.endswith("-plan") or case == "plan-is-not-evidence":
        previous = plan_helper_placement(request, evidence, now=now)
        reason = "placement_plan"
        if case in {
            "cross-job-plan",
            "changed-scope-plan",
            "changed-authority-plan",
            "replaced-launch-plan",
        }:
            field = {
                "cross-job-plan": "job_id",
                "changed-scope-plan": "scope_id",
                "changed-authority-plan": "authority_generation",
                "replaced-launch-plan": "launch_generation",
            }[case]
            request = replace(request, binding=replace(request.binding, **{field: "other"}))
            evidence = replace(evidence, binding=request.binding)
        elif case == "replaced-host-plan":
            evidence = replace(evidence, host_id="host-other", parent_host_id="host-other")
        elif case == "build-replaced-parent-plan":
            evidence = replace(evidence, parent_host_id="host-other")
        elif case == "expired-plan":
            now = 125
            evidence = replace(evidence, observed_at=121, expires_at=140)
        elif case == "changed-policy-plan":
            request = replace(request, sandbox=replace(request.sandbox, allow_network=True))
            evidence = replace(evidence, sandbox_fingerprint=request.sandbox_fingerprint)
        elif case == "plan-is-not-evidence":
            evidence = previous
            reason = "placement_evidence"
        else:
            evidence = replace(evidence, protected_relay=False)
            reason = "placement_isolation"
    else:
        raise AssertionError(case)
    with pytest.raises(HarnessSandboxValidationError) as refusal:
        plan_helper_placement(request, evidence, now=now, previous_plan=previous)
    assert refusal.value.reason == reason
    if case.startswith(("root-", "ambiguous-")) or case == "parent-grant":
        assert refusal.value.client_message != "The requested sandbox policy cannot be enforced."

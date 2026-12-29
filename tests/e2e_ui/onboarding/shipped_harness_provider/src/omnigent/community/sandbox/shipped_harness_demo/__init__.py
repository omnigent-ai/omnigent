"""A provider whose single profile ships only the Claude and Codex CLIs.

Provisioning is disconnected: launches fail before any resource is requested,
so the browser test exercises discovery and create-time checks only.
"""

from __future__ import annotations

from typing import ClassVar

from pydantic import BaseModel, ConfigDict

from omnigent.onboarding.sandboxes.kubernetes import KubernetesSandboxLauncher
from omnigent.onboarding.sandboxes.profiles import (
    ProviderSandboxProfile,
    SandboxProfileChanged,
    SandboxProfileContext,
)
from omnigent.onboarding.sandboxes.registry import (
    SandboxProviderContribution,
    SandboxProviderMetadata,
)
from omnigent.onboarding.sandboxes.types import SandboxError

PROFILE = {
    "id": "claude-codex-image",
    "name": "Claude and Codex image",
    "description": "An image with only the Claude and Codex CLIs installed.",
    "revision": "1",
    "harnesses": ["claude-native", "codex-native"],
}


class ShippedHarnessConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class ShippedHarnessSandboxLauncher(KubernetesSandboxLauncher):
    provider: ClassVar[str] = "shipped_harness_demo"
    manages_profiles: ClassVar[bool] = True

    def __init__(self, *, config: ShippedHarnessConfig) -> None:
        super().__init__(namespace="shipped-harness-test")

    def list_profiles(self, context: SandboxProfileContext) -> list[ProviderSandboxProfile]:
        return [ProviderSandboxProfile(**PROFILE)]

    def select_profile(
        self, context: SandboxProfileContext, profile: ProviderSandboxProfile
    ) -> None:
        if (profile.id, profile.revision) != (PROFILE["id"], PROFILE["revision"]):
            raise SandboxProfileChanged("Sandbox profile changed; refresh the profile choices")

    def prepare_for_launch(self, *, agent_name: str | None = None) -> None:
        raise SandboxError("Provisioning is disconnected in this browser test.")


def contribution() -> SandboxProviderContribution:
    return SandboxProviderContribution(
        name="omnigent-shipped-harness-test-provider",
        providers={
            "shipped_harness_demo": SandboxProviderMetadata(
                name="shipped_harness_demo",
                launcher_class=(
                    "omnigent.community.sandbox.shipped_harness_demo:ShippedHarnessSandboxLauncher"
                ),
                config_model=ShippedHarnessConfig,
                manages_profiles=True,
            ),
        },
    )

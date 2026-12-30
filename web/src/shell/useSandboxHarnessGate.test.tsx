// Unit tests for `useSandboxHarnessGate` — which declared harness list gates a new
// sandbox, and the message a harness it leaves out shows.
import { renderHook } from "@testing-library/react";
import type { ReactNode } from "react";
import { describe, expect, it } from "vitest";

import { CapabilitiesProvider } from "@/lib/CapabilitiesContext";
import { FALLBACK_SERVER_INFO, type ServerInfo } from "@/lib/capabilities";
import type { SandboxProfile } from "@/lib/sandboxProfilesApi";
import { useSandboxHarnessGate } from "./useSandboxHarnessGate";

const SHIPPED: ServerInfo = {
  ...FALLBACK_SERVER_INFO,
  sandbox_provider_harnesses: {
    modal: ["claude-native", "native-pi"],
    other: ["codex-native"],
    empty: [],
  },
};

function gate(
  info: ServerInfo | "loading",
  sandboxSelected: boolean,
  profile: Pick<SandboxProfile, "name" | "provider" | "harnesses"> | null,
  provider: string | null,
) {
  const wrapper = ({ children }: { children: ReactNode }) => (
    <CapabilitiesProvider info={info}>{children}</CapabilitiesProvider>
  );
  return renderHook(() => useSandboxHarnessGate(sandboxSelected, profile, provider), { wrapper })
    .result.current;
}

describe("useSandboxHarnessGate", () => {
  it("gates on the provider's list when no profile declares one, folding aliases", () => {
    const { harnesses, notInstalledMessage } = gate(SHIPPED, true, null, "modal");
    expect(harnesses).toEqual(new Set(["claude-native", "pi-native"]));
    expect(notInstalledMessage("Codex")).toBe(
      "Codex isn't installed on this sandbox. Choose another harness.",
    );
  });

  it("lets the selected profile's own list win, with the profile in the message", () => {
    const profile = { name: "Build image", provider: "modal", harnesses: ["codex-native"] };
    const { harnesses, notInstalledMessage } = gate(SHIPPED, true, profile, "modal");
    expect(harnesses).toEqual(new Set(["codex-native"]));
    expect(notInstalledMessage("Pi")).toBe(
      "Pi isn't installed on the Build image sandbox profile. Choose another harness or profile.",
    );
  });

  it("reads the provider a profile runs on when the profile declares nothing", () => {
    const profile = { name: "Build image", provider: "other", harnesses: null };
    const { harnesses, notInstalledMessage } = gate(SHIPPED, true, profile, "modal");
    expect(harnesses).toEqual(new Set(["codex-native"]));
    expect(notInstalledMessage(undefined)).toBe(
      "This harness isn't installed on this sandbox. Choose another harness.",
    );
  });

  it.each([
    ["the provider's", null, "empty", "on this sandbox."],
    [
      "a profile's",
      { name: "Build image", provider: "modal", harnesses: [] },
      "modal",
      "on the Build image sandbox profile.",
    ],
  ])("gates every harness on %s empty list", (_case, profile, provider, place) => {
    const { harnesses, notInstalledMessage } = gate(SHIPPED, true, profile, provider);
    expect(harnesses).toEqual(new Set());
    expect(notInstalledMessage("Codex")).toContain(`Codex isn't installed ${place}`);
  });

  it.each([
    ["a host target", false, "modal"],
    ["a provider that declares nothing", true, "plain"],
    ["an undeclared provider named like an inherited property", true, "constructor"],
  ])("gates nothing for %s", (_case, sandboxSelected, provider) => {
    expect(gate(SHIPPED, sandboxSelected, null, provider).harnesses).toBeNull();
  });
});

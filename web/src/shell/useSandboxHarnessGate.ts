// The harnesses a new sandbox ships, for New Chat's "Not installed" gate. The selected
// profile's list wins; without one, the provider's `sandbox.harnesses` decide, as the
// server does at session create.

import { useCallback, useMemo } from "react";

import { useServerInfo } from "@/lib/CapabilitiesContext";
import { profileHarnessId } from "@/lib/harnessAliases";
import type { SandboxProfile } from "@/lib/sandboxProfilesApi";

export interface SandboxHarnessGate {
  /** Comparable ids the new sandbox ships; null when nothing declares them, so nothing is gated. */
  harnesses: ReadonlySet<string> | null;
  /** Why a harness off that list can't run, naming the fix. */
  notInstalledMessage: (name: string | undefined) => string;
}

function notInstalledOnProfileMessage(
  name: string | undefined,
  profileName: string | undefined,
): string {
  return `${name ?? "This harness"} isn't installed on the ${profileName ?? "selected"} sandbox profile. Choose another harness or profile.`;
}

function notInstalledOnSandboxMessage(name: string | undefined): string {
  return `${name ?? "This harness"} isn't installed on this sandbox. Choose another harness.`;
}

/** The provider's own declared list. An inherited or non-list entry declares nothing. */
function declaredProviderHarnesses(
  declarations: Record<string, string[]> | undefined,
  provider: string,
): readonly string[] | null {
  if (!declarations || !Object.hasOwn(declarations, provider)) return null;
  const declared: unknown = declarations[provider];
  return Array.isArray(declared) ? declared : null;
}

/**
 * Read the harness list a new sandbox ships.
 *
 * @param sandboxSelected - Whether New Chat launches on a new sandbox; nothing is gated otherwise.
 * @param profile - The sandbox profile the launch runs on, if any.
 * @param provider - The provider the launch runs on when no profile names one.
 * @returns The comparable shipped ids, and the message for a harness off the list.
 */
export function useSandboxHarnessGate(
  sandboxSelected: boolean,
  profile: Pick<SandboxProfile, "name" | "provider" | "harnesses"> | null | undefined,
  provider: string | null,
): SandboxHarnessGate {
  const info = useServerInfo();
  const profileHarnesses = sandboxSelected ? profile?.harnesses : null;
  const sandboxProvider = profile?.provider ?? provider;
  const providerHarnesses =
    sandboxSelected && info !== "loading" && sandboxProvider
      ? declaredProviderHarnesses(info.sandbox_provider_harnesses, sandboxProvider)
      : null;
  const declared = profileHarnesses ?? providerHarnesses;
  const harnesses = useMemo(
    () => (declared ? new Set(declared.map(profileHarnessId)) : null),
    [declared],
  );
  const profileName = profileHarnesses ? profile?.name : null;
  const notInstalledMessage = useCallback(
    (name: string | undefined) =>
      profileName !== null
        ? notInstalledOnProfileMessage(name, profileName)
        : notInstalledOnSandboxMessage(name),
    [profileName],
  );
  return { harnesses, notInstalledMessage };
}

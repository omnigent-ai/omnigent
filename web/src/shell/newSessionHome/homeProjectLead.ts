// Whether a project created from the home composer can start its Lead on the chosen agent.

import { canonicalNativeHarness } from "@/lib/nativeHarnessModes";
import { identityPermissionModes } from "@/projectHome/FactoryIdentitySettings";

// Native harnesses whose Factory roles start in an approval-asking mode when none is saved.
const ROLE_DEFAULT_HARNESSES = new Set(["claude-native", "codex-native"]);

/**
 * Why the project's Lead couldn't start, or `null` when it can. On any other native
 * harness, a role starts only with a saved mode Factory offers it.
 */
export function homeProjectLeadIssue({
  harness,
  agentName,
  permissionMode,
  modesSaved,
}: {
  /** The agent's native harness, or `null` for any other agent. */
  harness: string | null;
  agentName: string;
  /** The mode the project saves for its roles, if any. */
  permissionMode: string | undefined;
  /** Whether the server saves a project's permission mode. */
  modesSaved: boolean;
}): string | null {
  const native = harness ? canonicalNativeHarness(harness) : null;
  if (!native?.endsWith("-native") || ROLE_DEFAULT_HARNESSES.has(native) || permissionMode) {
    return null;
  }
  const offered = modesSaved ? identityPermissionModes(native) : [];
  if (offered.length === 0) {
    return `A project’s Lead can’t run on ${agentName} yet. Choose another agent.`;
  }
  const modes = new Intl.ListFormat("en", { type: "disjunction" }).format(
    offered.map(({ label }) => label),
  );
  return `A project’s Lead on ${agentName} needs the ${modes} permission mode. Choose one to continue.`;
}

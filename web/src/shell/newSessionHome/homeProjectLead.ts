// Whether a project created from the home composer can start its Lead on the chosen agent.

import {
  ACP_DEFAULT_PERMISSION_MODE,
  acpPermissionOptions,
  canonicalNativeHarness,
  nativeDefaultPermissionMode,
} from "@/lib/nativeHarnessModes";
import { identityPermissionModes } from "@/projectHome/FactoryIdentitySettings";

// Harnesses whose Factory roles start in an approval-asking mode when none is saved,
// on a server that doesn't declare its role modes.
const ROLE_DEFAULT_HARNESSES = new Set(["claude-native", "codex-native"]);

/**
 * Why the project's Lead couldn't start, or `null` when it can or the role modes
 * are still loading. A native harness without a declared role mode starts a role
 * only with a saved mode Factory offers it.
 */
export function homeProjectLeadIssue({
  harness,
  agentName,
  permissionMode,
  modesSaved,
  roleModes,
}: {
  /** The agent's native or ACP-mode harness, or `null` for any other agent. */
  harness: string | null;
  agentName: string;
  /** The mode the project saves for its roles, if any. */
  permissionMode: string | undefined;
  /** Whether the server saves a project's permission mode. */
  modesSaved: boolean;
  /** The server's declared role modes (`useFactoryRoleModes`), e.g. `pi-native` → `ask`. */
  roleModes: Readonly<Record<string, string>> | undefined;
}): string | null {
  const native = harness ? canonicalNativeHarness(harness) : null;
  if (
    roleModes === undefined ||
    !native?.endsWith("-native") ||
    ROLE_DEFAULT_HARNESSES.has(native) ||
    roleModes[native] ||
    permissionMode
  ) {
    return null;
  }
  const offered = modesSaved ? identityPermissionModes(native, roleModes) : [];
  if (offered.length === 0) {
    return `A project’s Lead can’t run on ${agentName} yet. Choose a Claude or Codex agent.`;
  }
  const modes = new Intl.ListFormat("en", { type: "disjunction" }).format(
    offered.map(({ label }) => label),
  );
  return `A project’s Lead on ${agentName} needs the ${modes} permission mode. Choose one to continue.`;
}

/**
 * The mode a project uses in place of one that skips approval: the harness's most
 * hands-off mode Factory offers when a project can save it, else the harness default.
 *
 * @param roleModes - The server's declared role modes; an ACP harness offers its
 *   modes, Accept edits last, only once they are declared.
 */
export function homeProjectFallbackMode(
  harness: string | null,
  modesSaved: boolean,
  roleModes: Readonly<Record<string, string>> = {},
): string | null {
  // Factory offers modes from most to least careful, so the last is the automatic reviewer.
  const offered = modesSaved ? identityPermissionModes(harness, roleModes) : [];
  const acpDefault = acpPermissionOptions(harness).length > 0 ? ACP_DEFAULT_PERMISSION_MODE : null;
  return offered[offered.length - 1]?.value ?? nativeDefaultPermissionMode(harness) ?? acpDefault;
}

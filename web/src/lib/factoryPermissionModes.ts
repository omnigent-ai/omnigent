import { CLAUDE_NATIVE_PERMISSION_MODES } from "@/lib/claudePermissionMode";
import {
  AGY_NATIVE_SKIP_MODES,
  APPROVAL_SKIPPING_PERMISSION_MODES,
  CODEX_NATIVE_APPROVAL_MODES,
  CURSOR_NATIVE_EXEC_MODES,
  DEVIN_NATIVE_PERMISSION_MODES,
  PI_NATIVE_PERMISSION_MODES,
  canonicalNativeHarness,
} from "@/lib/nativeHarnessModes";

/**
 * The modes offered for each native harness, from most to least careful. Auto, or
 * the harness's own reviewer, is the most hands-off; a harness not listed offers none.
 * A ``declared`` harness offers its modes only once the server declares its role mode.
 */
export const OFFERED_MODES: Record<
  string,
  { modes: { value: string; label: string }[]; offer: string[]; declared?: boolean }
> = {
  "claude-native": {
    modes: CLAUDE_NATIVE_PERMISSION_MODES,
    offer: ["default", "plan", "acceptEdits", "auto"],
  },
  "codex-native": {
    modes: CODEX_NATIVE_APPROVAL_MODES,
    offer: ["read-only", "ask-for-approval", "approve-for-me"],
  },
  "cursor-native": {
    modes: CURSOR_NATIVE_EXEC_MODES,
    offer: ["ask", "plan", "auto-review"],
  },
  "devin-native": {
    modes: DEVIN_NATIVE_PERMISSION_MODES,
    offer: ["accept-edits", "smart"],
  },
  "antigravity-native": { modes: AGY_NATIVE_SKIP_MODES, offer: [] },
  "pi-native": { modes: PI_NATIVE_PERMISSION_MODES, offer: ["ask"], declared: true },
};

/**
 * The permission modes a role on *harness* may be given; none that skips approval.
 *
 * @param harness - The role's harness, e.g. ``"pi-native"``.
 * @param roleModes - The server's declared role modes (``useFactoryRoleModes``); a
 *   server that doesn't declare one for Pi can't launch Pi in a mode that asks.
 *   `undefined`, while they load, offers Pi none.
 */
export function identityPermissionModes(
  harness: string | null | undefined,
  roleModes: Readonly<Record<string, string>> = {},
): { value: string; label: string }[] {
  const canonical = harness ? canonicalNativeHarness(harness) : "";
  const entry = OFFERED_MODES[canonical];
  if (!entry || (entry.declared && !roleModes[canonical])) return [];
  return entry.offer.flatMap((value) => {
    const mode = entry.modes.find((option) => option.value === value);
    return mode && !APPROVAL_SKIPPING_PERMISSION_MODES.has(value)
      ? [{ value, label: mode.label }]
      : [];
  });
}

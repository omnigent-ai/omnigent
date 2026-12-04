import { CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE } from "@/lib/claudePermissionMode";
import {
  APPROVAL_SKIPPING_PERMISSION_MODES,
  CODEX_NATIVE_APPROVAL_MODES,
  CODEX_NATIVE_DEFAULT_APPROVAL_MODE,
} from "@/lib/nativeHarnessModes";
import { PROJECT_IDENTITY_LABEL_KEY } from "@/lib/personaAvatar";

/**
 * Lead and role sessions never run in a mode that skips approvals; auto is the most
 * hands-off they offer. Mirrors omnigent/server/role_session_modes.py.
 */
export function withoutApprovalSkippingModes<Option extends { value: string }>(
  options: readonly Option[],
): Option[] {
  return options.filter((option) => !APPROVAL_SKIPPING_PERMISSION_MODES.has(option.value));
}

/** Whether *session* is a project's Lead or one of its role sessions. */
export function isProjectRoleSession(
  session:
    | { projectMainSession?: boolean; labels?: Readonly<Record<string, string>> | null }
    | null
    | undefined,
): boolean {
  if (!session) return false;
  return Boolean(session.projectMainSession || session.labels?.[PROJECT_IDENTITY_LABEL_KEY]);
}

/**
 * The launch args that keep a Lead in the manual mode its person picked, or `null`.
 *
 * The server starts a Lead whose args name no mode in its harness's auto mode, so the
 * manual picks must be named: Claude Code's Manual, and Codex's Default as Codex's own
 * ask-for-approval preset. Mirrors omnigent/server/role_session_modes.py.
 *
 * @param claudeMode The picked Claude Code mode, or `null` when the agent isn't Claude Code.
 * @param codexMode The picked Codex preset, or `null` when the agent isn't Codex.
 */
export function leadManualModeLaunchArgs({
  claudeMode,
  codexMode,
}: {
  claudeMode: string | null;
  codexMode: string | null;
}): string[] | null {
  if (claudeMode === CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE) {
    return ["--permission-mode", CLAUDE_NATIVE_DEFAULT_PERMISSION_MODE];
  }
  if (codexMode === CODEX_NATIVE_DEFAULT_APPROVAL_MODE) {
    const askForApproval = CODEX_NATIVE_APPROVAL_MODES.find(
      (mode) => mode.value === "ask-for-approval",
    );
    return askForApproval ? [...askForApproval.args] : null;
  }
  return null;
}

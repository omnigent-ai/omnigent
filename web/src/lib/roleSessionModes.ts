import { APPROVAL_SKIPPING_PERMISSION_MODES } from "@/lib/nativeHarnessModes";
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

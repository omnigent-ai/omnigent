import type { Conversation } from "@/hooks/useConversations";
import { canReadLevel, isOwnerLevel, LEVEL_OWNER } from "@/lib/permissionsApi";

/** Infer ownership independently of the server's visibility query parameter. */
export function sessionVisibility(
  row: Pick<Conversation, "owner" | "permission_level">,
  viewerId: string | null,
): "mine" | "shared" {
  // Admin permissions do not change who owns a session.
  if (viewerId !== null && row.owner) return row.owner === viewerId ? "mine" : "shared";
  const level = row.permission_level;
  if (level != null && canReadLevel(level) && !isOwnerLevel(level)) return "shared";
  // Older single-user servers omit ownership; unknown rows must not appear as shared.
  return "mine";
}

export function filterSessionScope(
  rows: Conversation[],
  scope: "mine" | "shared",
  viewerId: string | null,
): Conversation[] {
  return rows.filter((row) => !row.archived && sessionVisibility(row, viewerId) === scope);
}

/**
 * The viewer named by rows from owner-scoped lists: the one owner of the rows the
 * server grants owner level. Null when no row qualifies or their owners differ.
 */
export function viewerFromOwnedRows(
  rows: readonly Pick<Conversation, "owner" | "permission_level">[],
): string | null {
  let viewer: string | null = null;
  for (const row of rows) {
    if (!row.owner || row.permission_level !== LEVEL_OWNER) continue;
    if (viewer !== null && row.owner !== viewer) return null;
    viewer = row.owner;
  }
  return viewer;
}

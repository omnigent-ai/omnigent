import type { Conversation } from "@/hooks/useConversations";
import { rowSessionState, type SessionState } from "@/hooks/useSessionState";
import { useTicketSessionRow } from "./FactoryTicketRoles";

/** Status wording for a team role session. */
export function teamSessionStatusLabel(
  state: SessionState | null,
  status: string | undefined,
): string {
  if (state?.kind === "awaiting") return "Needs response";
  if (state?.kind === "running") return state.background ? "Running in background" : "Running";
  if (state?.kind === "error") return "Failed";
  if (state?.kind === "disconnected") return "Disconnected";
  return status === "idle" ? "Idle" : "Unknown";
}

/**
 * A role session's status. A loaded session list's row is used when one holds it, with
 * no request; otherwise the session's own row, read and kept current as ticket cards
 * do. Empty until that read settles; "Unknown" when a read fails or finds no session.
 */
export function useTeamSessionStatus(
  sessionId: string | null,
  listed: Conversation | null | undefined,
) {
  const { query, denied } = useTicketSessionRow(listed === undefined ? sessionId : null);
  if (listed === null) return { status: "Unknown", row: undefined };
  let row = listed;
  if (row === undefined) {
    if (denied || (query.isError && query.dataUpdatedAt === 0))
      return { status: "Unknown", row: undefined };
    row = query.data ?? undefined;
    if (!row) return { status: "", row };
  }
  return { status: teamSessionStatusLabel(rowSessionState(row), row.status), row };
}

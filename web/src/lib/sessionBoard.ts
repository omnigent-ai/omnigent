// Pure helpers for the session Board page (`/board`): place each session row in
// a work-state column. Kept free of React and store imports so the column rules
// are unit-testable on their own.

import type { Conversation } from "@/hooks/useConversations";
import { getSessionState, isSessionWorking, type SessionState } from "@/hooks/useSessionState";
import { latestErrorFromLabels } from "@/lib/sessionError";

/**
 * Session label recording the user's acceptance of a session's work. The client
 * sends the `board_revision` it reviewed; the server stores
 * `<revision>:<write id>` if that revision is still current. The work stays
 * accepted only while the stored revision is the row's `board_revision`. A
 * reopen stores `:<write id>`. No two writes store the same value.
 */
export const BOARD_ACCEPTED_LABEL_KEY = "omnigent.board.accepted";

export type BoardColumnId = "running" | "needs_you" | "needs_review" | "done";

export interface BoardColumn {
  id: BoardColumnId;
  title: string;
  /** Shown when the column has no cards. */
  empty: string;
}

/** Columns in the order the board renders them. */
export const BOARD_COLUMNS: readonly BoardColumn[] = [
  { id: "running", title: "Running", empty: "No agents are working." },
  { id: "needs_you", title: "Needs you", empty: "Nothing is waiting on you." },
  { id: "needs_review", title: "Needs review", empty: "Nothing to review." },
  { id: "done", title: "Done", empty: "Accepted sessions appear here." },
];

/**
 * The `board_revision` the stored acceptance covers, or null when the session
 * was never accepted or was reopened. A value without a write id was not stored
 * by an Accept, e.g. a raw revision a server without the Board kept as-is.
 */
export function boardAcceptedRevision(row: Pick<Conversation, "labels">): string | null {
  const [revision, writeId] = row.labels?.[BOARD_ACCEPTED_LABEL_KEY]?.split(":") ?? [];
  return revision && writeId ? revision : null;
}

/** Whether the user accepted the session's current revision. */
export function isBoardAccepted(row: Pick<Conversation, "labels" | "board_revision">): boolean {
  const revision = boardAcceptedRevision(row);
  return revision !== null && revision === row.board_revision;
}

/**
 * The row's badge state, including the persisted latest-activity error the
 * sidebar also reads, so both surfaces flag the same sessions.
 */
export function boardSessionState(row: Conversation): SessionState | null {
  return getSessionState(row, latestErrorFromLabels(row.labels, row.host_online));
}

/**
 * The column a session belongs in. Waiting on the user and running work win
 * over acceptance, and work still running, even behind a failure, is never
 * Done; a failed turn, errored activity or a disconnected host needs the user
 * until it is accepted; any other idle session needs review until accepted.
 */
export function boardColumn(row: Conversation): BoardColumnId {
  const state = boardSessionState(row);
  if (state?.kind === "awaiting") return "needs_you";
  if (state?.kind === "running") return "running";
  if (isBoardAccepted(row) && !isSessionWorking(row)) return "done";
  if (state?.kind === "error" || state?.kind === "disconnected") return "needs_you";
  return "needs_review";
}

/** Whether a card offers Accept: nothing is running and it is not already accepted. */
export function canAcceptOnBoard(row: Conversation): boolean {
  if (isSessionWorking(row)) return false;
  const column = boardColumn(row);
  return (
    column === "needs_review" ||
    (column === "needs_you" && boardSessionState(row)?.kind === "error")
  );
}

/**
 * Split live session rows into board columns, newest activity first. Archived
 * rows and client-only placeholders for sessions still being created are left
 * out.
 */
export function groupBoardColumns(
  rows: readonly Conversation[],
): Record<BoardColumnId, Conversation[]> {
  const columns: Record<BoardColumnId, Conversation[]> = {
    running: [],
    needs_you: [],
    needs_review: [],
    done: [],
  };
  const newestFirst = rows
    .filter((row) => !row.archived && !row.provisional)
    .sort((a, b) => b.updated_at - a.updated_at);
  for (const row of newestFirst) columns[boardColumn(row)].push(row);
  return columns;
}

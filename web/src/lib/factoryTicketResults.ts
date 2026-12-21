// A bounded, permission-aware read of the final comment for the current completion.
import { factoryKeys } from "./factoryApi";
import { authenticatedFetch } from "./identity";
import { apiErrorFromResponse } from "./sessionsApi";

export type TicketFinalResult = {
  stage_id: string;
  last_position: number;
  stage_settings_fingerprint: string;
} & (
  | {
      state: "present";
      result: {
        event_id: string;
        position: number;
        text: string;
        user_id: string | null;
        session_id: string | null;
        created_at: number;
      };
    }
  | {
      state: "absent" | "not_completed" | "unavailable";
      result: null;
      reason?: "history_limit" | "unreadable_history";
    }
);

export const ticketFinalResultKey = (projectId: string, ticketId: string) =>
  [...factoryKeys.ticket(projectId, ticketId), "final-result"] as const;

export async function getTicketFinalResult(
  projectId: string,
  ticketId: string,
  signal: AbortSignal,
): Promise<TicketFinalResult> {
  const response = await authenticatedFetch(
    `/v1/projects/${encodeURIComponent(projectId)}/tickets/${encodeURIComponent(ticketId)}/final-result`,
    { signal },
  );
  if (!response.ok) throw await apiErrorFromResponse(response);
  return response.json();
}

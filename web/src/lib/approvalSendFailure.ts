import { ApiError } from "@/lib/sessionsApi";

/** Why an answer to a pending prompt didn't reach the server. */
export type ApprovalSendFailureReason = "offline" | "forbidden" | "failed" | "in_flight";

/** A verdict the server didn't take. The card keeps it so Retry can send it again. */
export interface ApprovalSendFailure {
  reason: ApprovalSendFailureReason;
  action: "accept" | "decline" | "cancel";
  content?: Record<string, unknown>;
  meta?: Record<string, unknown>;
}

/** Classifies a failed verdict POST: a 403 is a read-only viewer, a network error is offline. */
export function approvalSendFailureReason(error: unknown): ApprovalSendFailureReason {
  if (error instanceof ApiError) return error.status === 403 ? "forbidden" : "failed";
  if (typeof navigator !== "undefined" && navigator.onLine === false) return "offline";
  return error instanceof TypeError ? "offline" : "failed";
}

import { create } from "zustand";

/**
 * Recovery feedback for a refused composer command (/loop, /model), keyed by
 * session: a request can outlive its composer, and the remounted one reports it.
 */
export interface LoopCommandFeedback {
  /** Absent when the failure was already reported somewhere the user saw. */
  hint?: string;
  restoreDraft?: string;
}

export const useLoopCommandFeedback = create<ReadonlyMap<string, LoopCommandFeedback>>(
  () => new Map(),
);

export function setLoopCommandFeedback(sessionId: string, feedback?: LoopCommandFeedback): void {
  useLoopCommandFeedback.setState((previous) => {
    const next = new Map(previous);
    if (feedback) next.set(sessionId, feedback);
    else next.delete(sessionId);
    return next;
  }, true);
}

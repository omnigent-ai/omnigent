// The sender stays unavailable until the session has an agent.

import { type ReactNode, createContext, useContext, useMemo } from "react";
import { useSendCommentsToAgent } from "@/hooks/useComments";

interface CommentSender {
  /** Fire the POST /comments/send mutation. */
  mutate: ReturnType<typeof useSendCommentsToAgent>["mutate"];
  /** True while a `mutate` call is in flight. */
  isPending: boolean;
}

const CommentSenderContext = createContext<CommentSender | null>(null);

/**
 * Provides a `CommentSender` to descendants when `agentId` is non-null.
 * When `agentId` is `null`, the context value is `null` and descendants
 * see "no sender available" — they should hide any send-comments UI.
 *
 * Pass `agentId` directly; this component handles the null branch
 * internally so the caller doesn't need a Rules-of-Hooks-safe
 * conditional render.
 *
 * @param sessionId - Active conversation id, e.g. ``"conv_abc123"``.
 * @param agentId - Resolved agent id, or null when no agent is
 *   registered for the current server.
 */
export function CommentSenderProvider({
  sessionId,
  agentId,
  children,
}: {
  sessionId: string;
  agentId: string | null;
  children: ReactNode;
}) {
  const mutation = useSendCommentsToAgent(sessionId, agentId ?? "");
  const value = useMemo(
    () => (agentId === null ? null : { mutate: mutation.mutate, isPending: mutation.isPending }),
    [agentId, mutation.mutate, mutation.isPending],
  );
  return <CommentSenderContext.Provider value={value}>{children}</CommentSenderContext.Provider>;
}

/**
 * Read the ambient `CommentSender` from context.
 *
 * Returns `null` when not wrapped in a provider, or when the provider
 * was given a null `agentId`. Callers MUST null-check before invoking
 * `mutate` — and should hide any "Send to agent" UI in that case.
 */
export function useOptionalCommentSender(): CommentSender | null {
  return useContext(CommentSenderContext);
}

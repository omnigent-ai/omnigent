// What Otto is doing right now, under its chat: the session view's working row while it
// works on the person's turn, a note while a card waits on them, and the error a failed
// turn left, so the page never looks stuck.
import { useQueryClient } from "@tanstack/react-query";
import { useEffect } from "react";

import { WorkingIndicatorRow, computeIsTurnActive } from "@/components/chat/chatBubbleParts";
import { ConversationScopeContext } from "@/components/chat/conversationScope";
import { useConversationEntryValue } from "@/hooks/useConversationEntryState";
import { useSession } from "@/hooks/useSession";
import { ensureConversationStreamed } from "@/store/chatStore";

export const OTTO_WAITING_ON_CARD = "Otto is waiting for your answer on the card above.";

/** The person-facing line for a failed turn, from the reason the server recorded. */
export function ottoTurnFailedText(reason: string | null | undefined): string {
  const detail = reason?.trim().replace(/\.?$/, ".");
  return `Otto couldn't finish that.${detail ? ` ${detail}` : ""} Try sending it again.`;
}

export function OttoTurnStatus({
  sessionId,
  personsTurn,
  sending,
  waitingOnCard,
  errorShown,
}: {
  sessionId: string;
  /** The newest turn is one the person started; Otto's background turns stay quiet. */
  personsTurn: boolean;
  /** The person's message is on its way from this page. */
  sending: boolean;
  /** An ask-first card is still waiting on the person's answer. */
  waitingOnCard: boolean;
  /** The chat already ends with an error line, so this adds none. */
  errorShown: boolean;
}) {
  // The live status comes from Otto's session entry, as an embedded session reads its own.
  useEffect(() => {
    void ensureConversationStreamed(sessionId);
  }, [sessionId]);
  const sessionStatus = useConversationEntryValue(sessionId, (state) => state.sessionStatus);
  const { session } = useSession(sessionId);
  // The live status decides. The snapshot isn't refetched after a send, so it can still
  // say failed after a retry worked; it only supplies the reason.
  const failed = sessionStatus === "failed";
  const failure = failed && session?.status === "failed" ? (session.lastTaskError ?? null) : null;
  const queryClient = useQueryClient();
  // A turn that fails while the page is open: reload the snapshot for its reason.
  useEffect(() => {
    if (failed) void queryClient.invalidateQueries({ queryKey: ["session", sessionId] });
  }, [failed, queryClient, sessionId]);
  const working =
    !waitingOnCard && (sending || (personsTurn && computeIsTurnActive(sessionStatus, false)));

  return (
    <>
      <ConversationScopeContext.Provider value={sessionId}>
        <WorkingIndicatorRow show={working} />
      </ConversationScopeContext.Provider>
      {waitingOnCard && (
        <p role="status" className="pl-7 text-sm text-muted-foreground">
          {OTTO_WAITING_ON_CARD}
        </p>
      )}
      {!working && !waitingOnCard && personsTurn && failed && !errorShown && (
        <p role="alert" className="pl-7 text-sm text-destructive">
          {ottoTurnFailedText(failure?.title ?? failure?.message)}
        </p>
      )}
    </>
  );
}

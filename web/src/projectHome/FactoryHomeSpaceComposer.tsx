// The space session's composer, over a project's Home space, for a Reply to a selection there.

import { FullSessionChat } from "@/components/chat/FullSessionChat";
import { RenderErrorBoundary } from "@/components/RenderErrorBoundary";
import { appendReplyQuote } from "@/lib/replyDraft";
import { useSpaceComposerQuotes } from "@/lib/spaceComposerQuotes";
import { useConversationEntryState } from "@/hooks/useConversationEntryState";
import { conversationRegistry } from "@/store/conversationRegistry";
import { useChatStore } from "@/store/chatStore";

/**
 * The session's composer without its transcript. Its draft is the one this session's chat panel
 * on the board keeps, not the session page's. A Reply's quote waits in the queue until it shows.
 */
export function FactoryHomeSpaceComposer({
  sessionId,
  onSent,
  onSubmission,
}: {
  sessionId: string;
  onSent: () => void;
  onSubmission: (stableId: string) => void;
}) {
  // Re-render as the session loads, so a quote waiting for it is tried again.
  useConversationEntryState(sessionId);
  useSpaceComposerQuotes(
    sessionId,
    (quote) => {
      // The session's snapshot can bring back a message that never went out; the composer restores
      // it into an empty draft first, so the quote goes after it rather than replacing it.
      const entry = conversationRegistry.peek(sessionId)?.getState();
      if (!entry || entry.loadingConversation || entry.failedSendDraft) return false;
      useChatStore.getState().updateSideChatComposer(sessionId, (current) => ({
        ...current,
        ...appendReplyQuote(current, quote.text),
        autoFocus: true,
      }));
      return true;
    },
    "session_panel",
  );
  return (
    <RenderErrorBoundary name="chat" resetKey={sessionId}>
      <FullSessionChat
        sessionId={sessionId}
        composerOnly
        evenComposerPadding
        onSent={onSent}
        onSubmission={onSubmission}
      />
    </RenderErrorBoundary>
  );
}

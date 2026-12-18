// The space session's composer, over a project's Home space, for a Reply to a selection there.

import { FullSessionChat } from "@/components/chat/FullSessionChat";
import { RenderErrorBoundary } from "@/components/RenderErrorBoundary";
import { appendReplyQuote } from "@/lib/replyDraft";
import { useSpaceComposerQuotes } from "@/lib/spaceComposerQuotes";
import { useChatStore } from "@/store/chatStore";

/**
 * The session's composer without its transcript. Its draft is the one this session's chat panel
 * on the board keeps, not the session page's. A Reply's quote waits in the queue until it shows.
 */
export function FactoryHomeSpaceComposer({
  sessionId,
  onSent,
}: {
  sessionId: string;
  onSent: () => void;
}) {
  useSpaceComposerQuotes(sessionId, (quote) => {
    useChatStore.getState().updateSideChatComposer(sessionId, (current) => ({
      ...current,
      ...appendReplyQuote(current, quote.text),
      autoFocus: true,
    }));
    return true;
  });
  return (
    <RenderErrorBoundary name="chat" resetKey={sessionId}>
      <FullSessionChat sessionId={sessionId} composerOnly evenComposerPadding onSent={onSent} />
    </RenderErrorBoundary>
  );
}

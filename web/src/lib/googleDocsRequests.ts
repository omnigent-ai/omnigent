import { classifyGoogleDocsUrl } from "./googleDocs";
import { holdsInitialDraft, useChatStore } from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";

/** Ask the session's agent to review a Doc, through the normal chat send so policy applies. */
export async function requestGoogleDocReview(
  sessionId: string,
  url: string,
  isCurrent: () => boolean,
): Promise<void> {
  const link = classifyGoogleDocsUrl(url);
  if (link.kind !== "embed")
    throw new Error("Open a supported Google Doc before requesting review.");
  const chat = useChatStore.getState();
  const session =
    chat.conversationId === sessionId ? chat : conversationRegistry.peek(sessionId)?.getState();
  if (!session?.boundAgentId)
    throw new Error("Wait for this chat to connect before requesting review.");
  // Never queue behind a running turn or earlier queued messages.
  if (
    session.status === "streaming" ||
    session.sessionStatus === "running" ||
    holdsInitialDraft(session) ||
    chat.queuedMessages.some((message) => message.conversationId === sessionId)
  )
    throw new Error("The agent is busy. Request review once it finishes.");
  // The chat is shared: send the canonical URL, without the requester's account parameters.
  const text = `Review this Google Doc and its latest changes and comments: ${link.reference.canonicalUrl}\nAddress feedback with appropriate edits and replies in native comment threads where permitted. If the Doc is read-only or commenting is unavailable, provide findings and suggested changes in chat. Report missing Google access in chat.`;
  let failure: string | undefined;
  await chat.send(text, session.boundAgentId, undefined, {
    external: true,
    pinnedConversationId: sessionId,
    // The user or session may have changed while the send waited to post.
    beforePost: async () =>
      isCurrent() ? null : "The session changed. Request review again from the current session.",
    onDenied: () => {
      failure = "The session’s policy blocked the document review request.";
    },
    onError: (message, refused) => {
      failure = refused ? message : `${message} Check the chat for the request before retrying.`;
    },
  });
  if (failure !== undefined) throw new Error(failure);
}

import type { useNavigate } from "@/lib/routing";
import { getSessionDraft, setSessionDraft } from "@/lib/sessionDrafts";
import {
  newPendingSideChatId,
  SIDE_CHAT_COMMAND_PREFIX,
  usesNativeSideChatFork,
} from "@/lib/sideChat";
import { useChatStore } from "@/store/chatStore";

/**
 * Opens a side chat with *sessionId* on its page, without interrupting it. *quote*, such as a
 * ticket, is what the chat is about: quoted in its composer, ready for the question.
 */
export function startSideChat(
  navigate: ReturnType<typeof useNavigate>,
  {
    sessionId,
    harness,
    quote = "",
  }: { sessionId: string; harness?: string | null; quote?: string },
) {
  if (usesNativeSideChatFork(harness)) {
    // Codex forks in-process from a typed /side, so prefill the command.
    const about = quote ? `About ${quote.replace(/\s*\n\s*/g, "; ")}: ` : "";
    const existing = getSessionDraft(sessionId) ?? { text: "", files: [] };
    setSessionDraft(sessionId, { ...existing, text: `${SIDE_CHAT_COMMAND_PREFIX}${about}` });
  } else {
    // The rail opens this empty tab on the session's page; its first send creates the fork.
    const pendingId = newPendingSideChatId();
    const store = useChatStore.getState();
    store.requestSideChatFocus(pendingId, sessionId);
    store.openSideChatWithDraft(pendingId, quote, sessionId);
  }
  navigate(`/c/${encodeURIComponent(sessionId)}`);
}

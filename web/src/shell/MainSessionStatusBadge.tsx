import { SessionStateBadge } from "@/components/SessionStateBadge";
import { useMainSession } from "@/hooks/useMainSession";
import { useActiveRootSessionId } from "@/hooks/useSession";
import { useSessionIndicatorState } from "@/hooks/useSessionIndicatorState";
import { useLoadedConversation } from "@/hooks/useSidebarData";
import type { Conversation } from "@/hooks/useConversations";
import { useParams } from "@/lib/routing";

/**
 * The Main session's state beside the sidebar logo, as its sidebar row shows it: running,
 * needs a response, failed, or new messages. Nothing while it's idle and read, archived,
 * or not among the loaded rows.
 */
export function MainSessionStatusBadge() {
  const { state } = useMainSession();
  const conversation = useLoadedConversation(state?.session_id);
  if (conversation === undefined || conversation.archived) return null;
  return <MainSessionState conversation={conversation} />;
}

function MainSessionState({ conversation }: { conversation: Conversation }) {
  const { conversationId } = useParams<{ conversationId: string }>();
  // Active as the sidebar decides it for Main's row: the open session's top-level session, so
  // a child of Main counts. Until that resolves, the open session itself.
  const activeRootId = useActiveRootSessionId(conversationId ?? null);
  const isActive = (activeRootId ?? conversationId ?? null) === conversation.id;
  const { sessionState } = useSessionIndicatorState(conversation, isActive);
  if (sessionState === null) return null;
  return (
    <span data-testid="main-session-status">
      <SessionStateBadge state={sessionState} inSidebar />
    </span>
  );
}

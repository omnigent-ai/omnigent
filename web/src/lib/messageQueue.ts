import type { SessionStatus } from "@/lib/types";
import type { QueuedMessage } from "@/store/chatStore";

/** How the composer asks for one message to be dispatched. */
export interface ComposerSendOptions {
  /** Queue behind the running turn even with Always steer on (Mod+Enter's override). */
  queue?: boolean;
  /** Stop the running turn and send this message ahead of the queue (Mod+Alt+Enter). */
  interrupt?: boolean;
}

// Waiting on background work is a finished turn, so it does not block a send.
export function isTurnBlockingSend(
  status: "idle" | "streaming",
  sessionStatus: SessionStatus,
): boolean {
  return status === "streaming" || sessionStatus === "running";
}

// Preserve FIFO even with always-steer enabled or a transient idle status.
// Native side chats bypass the queue.
// A first message still held for startup can't be steered, so later sends queue behind it.
export function shouldQueueSend(
  conversationId: string | null,
  status: "idle" | "streaming",
  sessionStatus: SessionStatus,
  queuedMessages: QueuedMessage[],
  alwaysSteer = false,
  opensSideChat = false,
  holdsFirstMessage = false,
): boolean {
  if (conversationId === null) return false;
  if (holdsFirstMessage) return true;
  if (opensSideChat) return false;
  const hasQueued = queuedMessages.some((m) => m.conversationId === conversationId);
  if (alwaysSteer) return hasQueued;
  return isTurnBlockingSend(status, sessionStatus) || hasQueued;
}

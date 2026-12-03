import { createContext, useContext } from "react";
import { useConversationEntryValue } from "@/hooks/useConversationEntryState";
import { useChatStore, type ConversationState } from "@/store/chatStore";

/**
 * The conversation a bubble subtree belongs to. `null` (the default) means the
 * active/root conversation the root store projects — i.e. the main chat.
 *
 * A side-chat pane renders the SAME bubble components beside the main chat, but
 * those components reach back into the root store for interactive actions
 * (approve, retry, attachment URLs), which would target the main conversation.
 * `SideChatPane` overrides this with the child id so those actions target the
 * child instead.
 */
export const ConversationScopeContext = createContext<string | null>(null);

/**
 * The conversation id a bubble action should target: the scoped child when
 * inside a `ConversationScopeContext.Provider`, else the root store's active
 * conversation. Both hooks always run (no conditional-hook hazard); the root
 * subscription is simply unused when a scope is present.
 */
export function useScopedConversationId(): string | null {
  const scoped = useContext(ConversationScopeContext);
  const active = useChatStore((s) => s.conversationId);
  return scoped ?? active;
}

/**
 * One value from the scoped conversation's state. A side chat or grid pane scopes to a
 * session the root store doesn't project, so its value comes from that registry entry.
 */
export function useScopedConversationValue<T>(select: (state: ConversationState) => T): T {
  const scoped = useContext(ConversationScopeContext);
  const active = useChatStore((s) => s.conversationId);
  const entryId = scoped !== null && scoped !== active ? scoped : null;
  const fromRoot = useChatStore(select);
  const fromEntry = useConversationEntryValue(entryId, select);
  return entryId === null ? fromRoot : fromEntry;
}

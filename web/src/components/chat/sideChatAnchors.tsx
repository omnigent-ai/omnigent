// The parent transcript's side-chat anchors: the "Side chat from here" action on a
// response, and the "N side chats" link under each response a side chat was forked
// from. ChatPage provides the context around the transcript; bubbles read it, and
// outside it (a side chat's own pane, isolated tests) they offer neither.

import { useQuery, useQueryClient } from "@tanstack/react-query";
import { MessagesSquareIcon } from "lucide-react";
import { createContext, useCallback, useContext, useEffect, useMemo, useRef } from "react";
import type { ReactNode } from "react";
import { toast } from "sonner";

import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { useSession } from "@/hooks/useSession";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { createSideChat } from "@/lib/sessionsApi";
import {
  fetchSideChats,
  groupSideChatsByResponse,
  sideChatsQueryKey,
  type SideChatLink,
} from "@/lib/sideChatAnchors";
import { supportsSideChat, usesNativeSideChatFork } from "@/lib/sideChat";
import { isTempConvId } from "@/lib/tempConversationId";
import { useChatStore } from "@/store/chatStore";

interface SideChatAnchors {
  /** Side chats by the response they were forked from. */
  linksByResponse: ReadonlyMap<string, readonly SideChatLink[]>;
  /** Open a side chat in the Workspace rail. */
  openSideChat: (childId: string) => void;
  /**
   * Fork a side chat whose transcript ends at this response and open it. Absent where a
   * truncated side chat can't start: Codex forks its own side chats in-process.
   */
  startFromResponse?: (responseId: string) => Promise<void>;
}

const SideChatAnchorsContext = createContext<SideChatAnchors | null>(null);

/** The parent's side-chat anchors; `null` outside {@link SideChatAnchorsProvider}. */
export function useSideChatAnchors(): SideChatAnchors | null {
  return useContext(SideChatAnchorsContext);
}

/**
 * Provide side-chat anchors for the main transcript of `conversationId`. Reads the
 * side-chat list the Workspace rail already loads (the owner of the session's root is
 * the only one the server lists any to), and refreshes it when a side chat opens.
 */
export function SideChatAnchorsProvider({
  conversationId,
  harness,
  canStartSideChat,
  children,
}: {
  conversationId: string | null;
  harness: string | null | undefined;
  canStartSideChat: boolean;
  children: ReactNode;
}) {
  const queryClient = useQueryClient();
  const anchorsEnabled = isFeatureEnabled(useServerInfo(), "side_chat_anchors");
  // A side chat opened directly (`/c/<id>`) renders as a main chat, but has no side
  // chats of its own; wait for the session so it never flashes the action.
  const { session } = useSession(conversationId);
  const isSideChat =
    session === null ||
    session.sideChatParentId != null ||
    session.labels?.["omnigent.side_chat"] === "1";
  const enabled =
    anchorsEnabled &&
    conversationId !== null &&
    !isTempConvId(conversationId) &&
    !isSideChat &&
    supportsSideChat(harness, canStartSideChat);
  const { data: rows } = useQuery({
    queryKey: sideChatsQueryKey(conversationId ?? ""),
    queryFn: ({ signal }) => fetchSideChats(conversationId ?? "", signal),
    enabled,
  });
  // Every path that opens a new child (the action, `/side`, a selection, a draft tab's
  // first send) sets this signal, so this is the one place the list refreshes.
  const opened = useChatStore((s) => s.sideChatToOpen);
  useEffect(() => {
    // The Workspace rail watches the same query, so a disabled provider must not refetch it.
    if (enabled && conversationId !== null && opened?.parentId === conversationId) {
      if (!opened.childId.startsWith("pending:")) {
        void queryClient.invalidateQueries({ queryKey: sideChatsQueryKey(conversationId) });
      }
    }
  }, [enabled, opened, conversationId, queryClient]);

  const creating = useRef(false);
  const startFromResponse = useCallback(
    async (responseId: string) => {
      if (conversationId === null || creating.current) return;
      creating.current = true;
      try {
        const { childSessionId } = await createSideChat(conversationId, undefined, {
          upToResponseId: responseId,
        });
        const store = useChatStore.getState();
        store.requestSideChatFocus(childSessionId);
        store.openSideChatWithDraft(childSessionId, "", conversationId);
      } catch {
        toast.error("Couldn't start a side chat for this session.");
      } finally {
        creating.current = false;
      }
    },
    [conversationId],
  );
  const openSideChat = useCallback(
    (childId: string) => {
      if (conversationId !== null) {
        useChatStore.getState().openSideChatWithDraft(childId, "", conversationId);
      }
    },
    [conversationId],
  );

  const value = useMemo<SideChatAnchors | null>(
    () =>
      enabled
        ? {
            linksByResponse: groupSideChatsByResponse(rows ?? []),
            openSideChat,
            startFromResponse: usesNativeSideChatFork(harness) ? undefined : startFromResponse,
          }
        : null,
    [enabled, rows, openSideChat, startFromResponse, harness],
  );
  return (
    <SideChatAnchorsContext.Provider value={value}>{children}</SideChatAnchorsContext.Provider>
  );
}

/** "1 side chat" / "N side chats". */
export function sideChatCountLabel(count: number): string {
  return count === 1 ? "1 side chat" : `${count} side chats`;
}

const LINK_CLASS =
  "inline-flex w-fit items-center gap-1 rounded-md px-1 py-0.5 text-sm text-primary hover:bg-muted focus-visible:outline-2 focus-visible:outline-ring";

/**
 * The link under a response with side chats forked from it: one opens it in the
 * Workspace rail, several open a menu to pick from.
 */
export function SideChatAnchorLink({ links }: { links: readonly SideChatLink[] }) {
  const anchors = useSideChatAnchors();
  if (anchors === null || links.length === 0) return null;
  const label = sideChatCountLabel(links.length);
  const content = (
    <>
      <MessagesSquareIcon size={14} aria-hidden="true" />
      <span>{label}</span>
    </>
  );
  if (links.length === 1) {
    return (
      <button
        type="button"
        data-testid="side-chat-link"
        className={LINK_CLASS}
        onClick={() => anchors.openSideChat(links[0].id)}
      >
        {content}
      </button>
    );
  }
  return (
    <DropdownMenu>
      <DropdownMenuTrigger data-testid="side-chat-link" className={LINK_CLASS}>
        {content}
      </DropdownMenuTrigger>
      <DropdownMenuContent align="start">
        {links.map((link) => (
          <DropdownMenuItem
            key={link.id}
            data-testid="side-chat-link-item"
            onSelect={() => anchors.openSideChat(link.id)}
          >
            {link.label}
          </DropdownMenuItem>
        ))}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { useStore } from "zustand";
import { createStore } from "zustand/vanilla";
import { conversationRegistry } from "@/store/conversationRegistry";

interface ThreadDraftState {
  body: string;
  error: string | null;
  pending: boolean;
  awaitingAgent: { afterReplyAt: number; responseId: string | null } | null;
}

function createThreadDraft() {
  return createStore<ThreadDraftState>(() => ({
    body: "",
    error: null,
    pending: false,
    awaitingAgent: null,
  }));
}
type ThreadDraft = ReturnType<typeof createThreadDraft>;

function createDraftOwner(sessionId: string) {
  const drafts = new Map<string, ThreadDraft>();
  const reconcile = () => {
    const state = conversationRegistry.peek(sessionId)?.getState();
    const working =
      state &&
      (state.status === "streaming" ||
        state.sessionStatus === "running" ||
        state.sessionStatus === "waiting");
    for (const draft of drafts.values()) {
      const awaiting = draft.getState().awaitingAgent;
      if (!awaiting) continue;
      const response = state?.activeResponse;
      if (
        !working ||
        (response && response.state !== "streaming") ||
        (awaiting.responseId !== null && response?.responseId !== awaiting.responseId)
      )
        draft.setState({ awaitingAgent: null });
      else if (response && awaiting.responseId === null)
        draft.setState({ awaitingAgent: { ...awaiting, responseId: response.responseId } });
    }
  };
  return {
    drafts,
    subscribe: () => {
      const unsubscribe = conversationRegistry.subscribe((id) => {
        if (id === sessionId) reconcile();
      });
      const unsubscribeDisposed = conversationRegistry.subscribeDisposed((id) => {
        if (id === sessionId)
          for (const draft of drafts.values()) draft.setState({ awaitingAgent: null });
      });
      return () => {
        unsubscribe();
        unsubscribeDisposed();
      };
    },
    awaitAgentReply: (draft: ThreadDraft, afterReplyAt: number) => {
      draft.setState({ awaitingAgent: { afterReplyAt, responseId: null } });
      reconcile();
    },
  };
}

const ThreadDraftContext = createContext<ReturnType<typeof createDraftOwner> | null>(null);

/** Keep reply ownership and turn reconciliation alive while cards are unmounted. */
export function CommentThreadDraftProvider({
  sessionId,
  children,
}: {
  sessionId: string;
  children: ReactNode;
}) {
  const [owner] = useState(() => createDraftOwner(sessionId));
  useEffect(() => owner.subscribe(), [owner]);
  return <ThreadDraftContext.Provider value={owner}>{children}</ThreadDraftContext.Provider>;
}

export function useCommentThreadDraft(sessionId: string, commentId: string) {
  const providedOwner = useContext(ThreadDraftContext);
  const [localOwner] = useState(() => createDraftOwner(sessionId));
  const owner = providedOwner ?? localOwner;
  useEffect(
    () => (providedOwner ? undefined : localOwner.subscribe()),
    [providedOwner, localOwner],
  );
  let draft = owner.drafts.get(commentId);
  if (!draft) {
    draft = createThreadDraft();
    owner.drafts.set(commentId, draft);
  }
  return [useStore(draft), draft, owner.awaitAgentReply] as const;
}

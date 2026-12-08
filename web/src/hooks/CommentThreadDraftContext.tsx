import { createContext, useContext, useRef, useState, type ReactNode } from "react";
import { useStore } from "zustand";
import { createStore } from "zustand/vanilla";

interface ThreadDraftState {
  body: string;
  error: string | null;
  pending: boolean;
  awaitingAgent: { sentAt: number; responseId: string | null } | null;
}

function createThreadDraft() {
  return createStore<ThreadDraftState>(() => ({
    body: "",
    error: null,
    pending: false,
    awaitingAgent: null,
  }));
}

const ThreadDraftContext = createContext<Map<string, ReturnType<typeof createThreadDraft>> | null>(
  null,
);

/** Keep reply ownership while cards or the comments panel are unmounted. */
export function CommentThreadDraftProvider({ children }: { children: ReactNode }) {
  const drafts = useRef(new Map<string, ReturnType<typeof createThreadDraft>>());
  return (
    <ThreadDraftContext.Provider value={drafts.current}>{children}</ThreadDraftContext.Provider>
  );
}

export function useCommentThreadDraft(sessionId: string, commentId: string) {
  const drafts = useContext(ThreadDraftContext);
  const [localDraft] = useState(createThreadDraft);
  const key = JSON.stringify([sessionId, commentId]);
  const draft = drafts?.get(key) ?? localDraft;
  if (drafts && !drafts.has(key)) drafts.set(key, draft);
  return [useStore(draft), draft] as const;
}

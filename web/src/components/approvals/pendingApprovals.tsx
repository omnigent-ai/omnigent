// Prompts waiting on the viewer across their sessions, and answering them: the Inbox's cards and
// a space's pending-input popover share these, so an answer from either updates both at once.

import { useEffect, useRef, useState } from "react";
import { useQueries, useQueryClient, type Query } from "@tanstack/react-query";

import { ApprovalCard, type SubmitApprovalFn } from "@/components/blocks/ApprovalCard";
import type { Conversation } from "@/hooks/useConversations";
import { clearAskUserQuestionDraft } from "@/lib/askUserQuestionDrafts";
import { collectInboxItems, type InboxItem, type InboxSource } from "@/lib/inbox";
import {
  acknowledgeLocalElicitationResolution,
  affectedSessionIds,
  beginLocalElicitationResolution,
  cancelLocalElicitationResolution,
} from "@/lib/localElicitationResolutions";
import { approve, getSession } from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";

/** An optimistic verdict, mirroring the chat store's flip until the server drops the prompt. */
export interface ApprovalVerdict {
  action: "accept" | "decline" | "cancel";
  content?: Record<string, unknown>;
  _meta?: Record<string, unknown>;
  attempt?: string;
}

type RespondedMap = Record<string, ApprovalVerdict>;

/**
 * The pending prompts of `rows`, newest first: one snapshot fetch per row that reports pending
 * prompts. The count rides in the query key, so the updates stream's count patch (a new prompt,
 * or one answered elsewhere) refetches exactly that session; a row dropping to zero falls out.
 */
export function usePendingApprovalItems(rows: Conversation[], { enabled = true } = {}) {
  const pendingRows = enabled ? rows.filter((c) => (c.pending_elicitations_count ?? 0) > 0) : [];
  const snapshotQueries = useQueries({
    queries: pendingRows.map((row) => ({
      queryKey: ["inbox-elicitations", row.id, row.pending_elicitations_count, row.updated_at],
      queryFn: () => getSession(row.id),
      retry: 1,
      // The count and snapshot can disagree briefly while a native request re-parks.
      refetchInterval: (query: Query<Session>) =>
        query.state.data?.pendingElicitations?.length === 0 ||
        query.state.data?.pendingElicitations?.some((event) => {
          const params = event.params as Record<string, unknown> | undefined;
          return params?.native_delivery !== undefined;
        })
          ? 1000
          : false,
    })),
  });
  const sources: InboxSource[] = [];
  pendingRows.forEach((row, i) => {
    const snapshot = snapshotQueries[i]?.data;
    if (snapshot) sources.push({ row, pendingElicitations: snapshot.pendingElicitations ?? [] });
  });
  return { items: collectInboxItems(sources), sources, snapshotQueries };
}

/**
 * Answering prompts the way the chat store does: an optimistic flip, the resolve POST, and a
 * rollback on error. Success holds the answer in the local overlay, so every derived count (the
 * sidebar badge, the Inbox, a space) drops without waiting for the updates stream.
 * `snapshotVersionKey` changes when the snapshots refetch, which drops verdicts a newer native
 * delivery attempt superseded.
 */
export function useApprovalVerdicts(items: InboxItem[], snapshotVersionKey: string) {
  const queryClient = useQueryClient();
  const [responded, setResponded] = useState<RespondedMap>({});
  const pendingSubmissions = useRef(new Map<string, ApprovalVerdict>());

  // A newer delivery attempt supersedes optimistic sending, even if the
  // old POST is still in flight. Other prompts retain their refresh behavior.
  const isFirstRender = useRef(true);
  useEffect(() => {
    // Skip the first render — there are no stale verdicts yet.
    if (isFirstRender.current) {
      isFirstRender.current = false;
      return;
    }
    setResponded((prev) => {
      if (Object.keys(prev).length === 0) return prev;
      const stale = items
        .filter(({ elicitation }) => {
          const verdict = prev[elicitation.elicitationId];
          return (
            verdict &&
            (elicitation.nativeDelivery
              ? verdict.attempt !== elicitation.nativeDelivery.attempt
              : !pendingSubmissions.current.has(elicitation.elicitationId))
          );
        })
        .map(({ elicitation }) => elicitation.elicitationId);
      if (stale.length === 0) return prev;
      return Object.fromEntries(Object.entries(prev).filter(([id]) => !stale.includes(id)));
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [snapshotVersionKey]);

  /** The optimistic verdict for the prompt's current delivery attempt, if any. */
  const verdictFor = (item: InboxItem): ApprovalVerdict | undefined => {
    const optimistic = responded[item.elicitation.elicitationId];
    return optimistic?.attempt === item.elicitation.nativeDelivery?.attempt
      ? optimistic
      : undefined;
  };

  const makeSubmit = (item: InboxItem): SubmitApprovalFn => {
    return (elicitationId, action, content, meta) => {
      const attempt = item.elicitation.nativeDelivery?.attempt;
      const previous = pendingSubmissions.current.get(elicitationId);
      if (previous && previous.attempt === attempt) return;
      const verdict: ApprovalVerdict = {
        action,
        attempt,
        ...(content === undefined ? {} : { content }),
        ...(meta === undefined ? {} : { _meta: meta }),
      };
      pendingSubmissions.current.set(elicitationId, verdict);
      setResponded((prev) => ({ ...prev, [elicitationId]: verdict }));
      const holdToken = beginLocalElicitationResolution(
        elicitationId,
        affectedSessionIds(
          [item.row.id, item.resolveSessionId],
          (knownSessionId) =>
            queryClient.getQueryData<Session>(["session", knownSessionId])?.parentSessionId,
        ),
        { nativeDelivery: Boolean(item.elicitation.nativeDelivery) },
      );
      void approve(item.resolveSessionId, elicitationId, {
        action,
        ...(content === undefined ? {} : { content }),
        ...(meta === undefined ? {} : { _meta: meta }),
      }).then(
        () => {
          if (pendingSubmissions.current.get(elicitationId) !== verdict) return;
          pendingSubmissions.current.delete(elicitationId);
          acknowledgeLocalElicitationResolution(elicitationId, holdToken);
          clearAskUserQuestionDraft(elicitationId);
          void queryClient.invalidateQueries({ queryKey: ["conversations"] });
          if (item.elicitation.nativeDelivery) {
            const queryKey = ["inbox-elicitations", item.row.id];
            void queryClient
              .cancelQueries({ queryKey })
              .then(() => queryClient.invalidateQueries({ queryKey }));
          }
        },
        () => {
          if (pendingSubmissions.current.get(elicitationId) !== verdict) return;
          pendingSubmissions.current.delete(elicitationId);
          cancelLocalElicitationResolution(elicitationId, holdToken);
          // Roll back to pending so the buttons reappear and the user
          // can retry — same recovery the chat store uses.
          setResponded((prev) => {
            if (prev[elicitationId] !== verdict) return prev;
            const { [elicitationId]: _respondedVerdict, ...pendingVerdicts } = prev;
            return pendingVerdicts;
          });
        },
      );
    };
  };

  return { verdictFor, makeSubmit };
}

/** The session's own approval card for one pending prompt, answered through `onSubmit`. */
export function PendingApprovalCard({
  item,
  verdict,
  onSubmit,
  className,
}: {
  item: InboxItem;
  verdict: ApprovalVerdict | undefined;
  onSubmit: SubmitApprovalFn;
  className?: string;
}) {
  return (
    <ApprovalCard
      elicitationId={item.elicitation.elicitationId}
      message={item.elicitation.message}
      phase={item.elicitation.phase}
      policyName={item.elicitation.policyName}
      contentPreview={item.elicitation.contentPreview}
      requestedSchema={item.elicitation.requestedSchema}
      url={item.elicitation.url}
      nativeDelivery={
        verdict && item.elicitation.nativeDelivery
          ? {
              ...item.elicitation.nativeDelivery,
              state: "sending",
              action: verdict.action,
            }
          : item.elicitation.nativeDelivery
      }
      status={verdict && !item.elicitation.nativeDelivery ? "responded" : "pending"}
      response={verdict ?? null}
      askUserQuestion={item.elicitation.askUserQuestion}
      exitPlanMode={item.elicitation.exitPlanMode}
      fileEdit={item.elicitation.fileEdit}
      codexCommand={item.elicitation.codexCommand}
      allowAllEdits={item.elicitation.allowAllEdits}
      allowAutoMode={item.elicitation.allowAutoMode}
      permissionDirectories={item.elicitation.permissionDirectories}
      rememberScope={item.elicitation.rememberScope}
      codexPersistModes={item.elicitation.codexPersistModes}
      agyPermission={item.elicitation.agyPermission}
      onSubmit={onSubmit}
      requester={
        item.resolveSessionId !== item.row.id
          ? { sessionId: item.resolveSessionId, ancestorSessionId: item.row.id }
          : null
      }
      className={className}
    />
  );
}

// Prompts waiting on the viewer across their sessions, and answering them: the Inbox's cards and
// a space's pending-input popover share these, so an answer from either updates both at once.

import { useEffect, useRef, useState } from "react";
import { type QueryClient, useQueries, useQueryClient, type Query } from "@tanstack/react-query";

import { ApprovalCard, type SubmitApprovalFn } from "@/components/blocks/ApprovalCard";
import type { Conversation } from "@/hooks/useConversations";
import { clearAskUserQuestionDraft } from "@/lib/askUserQuestionDrafts";
import { collectInboxItems, type InboxItem, type InboxSource } from "@/lib/inbox";
import {
  acknowledgeLocalElicitationResolution,
  affectedSessionIds,
  beginLocalElicitationResolution,
  cancelLocalElicitationResolution,
  currentHoldToken,
  observeSessionPendingElicitations,
} from "@/lib/localElicitationResolutions";
import { approve, getSession, type SettledPrompt } from "@/lib/sessionsApi";
import type { Session } from "@/lib/types";

/**
 * Refetch a session's prompt snapshot now, cancelling a read already in flight so it cannot
 * overwrite the newer answer with a stale one.
 */
function refetchPendingSnapshot(queryClient: QueryClient, sessionId: string): void {
  const queryKey = ["inbox-elicitations", sessionId];
  void queryClient
    .cancelQueries({ queryKey })
    .then(() => queryClient.invalidateQueries({ queryKey }));
}

/**
 * The verdict to show on a card whose answer the server reported as settled differently.
 *
 * Shows what settled the prompt, never the answer this card submitted: `answered` shows
 * the recorded action, `closed` shows cancelled or expired, and `confirmed` (a native
 * terminal's outcome unknown here) shows neutrally as resolved elsewhere.
 */
export function verdictForSettledPrompt(settled: SettledPrompt, attempt?: string): ApprovalVerdict {
  if (settled.state === "answered" && settled.action !== null) {
    return { action: settled.action as ApprovalVerdict["action"], attempt };
  }
  if (settled.state === "closed" && settled.action === "cancel") {
    return { action: "cancel", attempt };
  }
  if (settled.state === "closed") {
    return { action: "auto_resolved", reason: "unanswered", attempt };
  }
  return { action: "auto_resolved", attempt };
}

/** An optimistic verdict, mirroring the chat store's flip until the server drops the prompt. */
export interface ApprovalVerdict {
  action: "accept" | "decline" | "cancel" | "auto_resolved";
  /** Set with `auto_resolved`: `unanswered` means the prompt expired before anyone answered. */
  reason?: "unanswered";
  content?: Record<string, unknown>;
  _meta?: Record<string, unknown>;
  attempt?: string;
}

type RespondedMap = Record<string, ApprovalVerdict>;

/**
 * The pending prompts of `rows`, newest first: one snapshot fetch per row that reports pending
 * prompts. The count and the pending revision ride in the query key. The revision changes on every
 * park and resolve, so a prompt answered and re-asked inside one stream tick (the count reads the
 * same both times) still refetches the snapshot. A server without the revision falls back to the
 * count and `updated_at`. A row dropping to zero falls out.
 */
export function usePendingApprovalItems(rows: Conversation[], { enabled = true } = {}) {
  const pendingRows = enabled ? rows.filter((c) => (c.pending_elicitations_count ?? 0) > 0) : [];
  const snapshotQueries = useQueries({
    queries: pendingRows.map((row) => ({
      queryKey: [
        "inbox-elicitations",
        row.id,
        row.pending_elicitations_count,
        row.pending_elicitations_revision ?? null,
        row.updated_at,
      ],
      queryFn: async () => {
        const readStartedAt = currentHoldToken();
        const session = await getSession(row.id);
        // A read that does not list a held prompt shows it resolved (see the observer).
        observeSessionPendingElicitations(
          row.id,
          (session.pendingElicitations ?? []).flatMap((event) =>
            typeof event.elicitation_id === "string" ? [event.elicitation_id] : [],
          ),
          readStartedAt,
        );
        return session;
      },
      retry: 1,
      // A row that leaves the waiting set drops its snapshot at once: its next prompt can repeat
      // this key, and a cached snapshot would show the answered prompt again.
      gcTime: 0,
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
 * Optimistically resolves prompts, rolling back failures and dropping verdicts a newer native
 * delivery attempt superseded when `snapshotVersionKey` changes.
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
        (response) => {
          if (pendingSubmissions.current.get(elicitationId) !== verdict) return;
          pendingSubmissions.current.delete(elicitationId);
          acknowledgeLocalElicitationResolution(elicitationId, holdToken);
          clearAskUserQuestionDraft(elicitationId);
          const settled = response.settled;
          if (settled !== undefined && !settled.matches) {
            // Settled by something other than this answer: never show the submitted answer.
            // The refetch below drops the card.
            setResponded((prev) =>
              prev[elicitationId] !== verdict
                ? prev
                : { ...prev, [elicitationId]: verdictForSettledPrompt(settled, attempt) },
            );
          }
          void queryClient.invalidateQueries({ queryKey: ["conversations"] });
          // Read the session's prompts again: the answer may have been followed by a
          // re-ask that the list row has not caught up with yet.
          refetchPendingSnapshot(queryClient, item.row.id);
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
          refetchPendingSnapshot(queryClient, item.row.id);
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
        verdict && verdict.action !== "auto_resolved" && item.elicitation.nativeDelivery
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

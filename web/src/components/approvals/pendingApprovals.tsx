// Prompts waiting on the viewer across their sessions, and answering them: the Inbox's cards and
// a space's pending-input popover share these, so an answer from either updates both at once.

import { useEffect, useRef, useState } from "react";
import { type QueryClient, useQueries, useQueryClient, type Query } from "@tanstack/react-query";

import { ApprovalCard, type SubmitApprovalFn } from "@/components/blocks/ApprovalCard";
import type { Conversation } from "@/hooks/useConversations";
import { type ApprovalSendFailure, approvalSendFailureReason } from "@/lib/approvalSendFailure";
import { clearAskUserQuestionDraft } from "@/lib/askUserQuestionDrafts";
import { collectInboxItems, type InboxItem, type InboxSource } from "@/lib/inbox";
import {
  acknowledgeLocalElicitationResolution,
  affectedSessionIds,
  beginLocalElicitationResolution,
  cancelLocalElicitationResolution,
} from "@/lib/localElicitationResolutions";
import { isEditorLevel } from "@/lib/permissionsApi";
import { approve, getSession } from "@/lib/sessionsApi";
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
      queryFn: () => getSession(row.id),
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
  // Verdicts the server didn't take, kept so their card can say so and offer Retry.
  const [failures, setFailures] = useState<Record<string, ApprovalSendFailure>>({});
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

  /** The verdict the server didn't take for this prompt, if its last send failed. */
  const failureFor = (item: InboxItem): ApprovalSendFailure | null =>
    failures[item.elicitation.elicitationId] ?? null;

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
      setFailures((prev) => omitKey(prev, elicitationId));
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
          // Read the session's prompts again: the answer may have been followed by a
          // re-ask that the list row has not caught up with yet.
          refetchPendingSnapshot(queryClient, item.row.id);
        },
        (error: unknown) => {
          if (pendingSubmissions.current.get(elicitationId) !== verdict) return;
          pendingSubmissions.current.delete(elicitationId);
          cancelLocalElicitationResolution(elicitationId, holdToken);
          // Back to pending with the verdict kept, so the card says it wasn't sent and offers Retry.
          setResponded((prev) => {
            if (prev[elicitationId] !== verdict) return prev;
            return omitKey(prev, elicitationId);
          });
          setFailures((prev) => ({
            ...prev,
            [elicitationId]: {
              reason: approvalSendFailureReason(error),
              action,
              ...(content === undefined ? {} : { content }),
              ...(meta === undefined ? {} : { meta }),
            },
          }));
        },
      );
    };
  };

  return { verdictFor, failureFor, makeSubmit };
}

function omitKey<T>(record: Record<string, T>, key: string): Record<string, T> {
  if (!(key in record)) return record;
  const { [key]: _omitted, ...rest } = record;
  return rest;
}

/** The session's own approval card for one pending prompt, answered through `onSubmit`. */
export function PendingApprovalCard({
  item,
  verdict,
  sendFailure = null,
  onSubmit,
  className,
}: {
  item: InboxItem;
  verdict: ApprovalVerdict | undefined;
  /** The verdict the server didn't take, if the last send failed. */
  sendFailure?: ApprovalSendFailure | null;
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
      sendFailure={verdict ? null : sendFailure}
      answerable={isEditorLevel(item.row.permission_level)}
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

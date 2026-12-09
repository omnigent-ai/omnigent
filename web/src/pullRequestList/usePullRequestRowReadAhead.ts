// Prefetch a rested list row's Changes into its page's cache through the shared read-ahead queue,
// one row per list and a few a minute per window, since the session's host shows no GitHub budget.

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useMemo, useRef, useSyncExternalStore } from "react";

import { pullRequestReadSessionOf } from "@/newPullRequestPage/hooks/pullRequestReadSession";
import {
  pullRequestPatchRevision,
  usePullRequestQueryContext,
} from "@/newPullRequestPage/hooks/usePullRequests";
import {
  changesReadsAhead,
  hostReadAheadHolds,
  stackWarmupHostOf,
  stackWarmupQueueFor,
} from "@/pullRequestPage/usePullRequestStackWarmup";
import { usePullRequestsV2 } from "@/lib/workspaceSurfaces";
import type { PullRequestListEntry } from "@/shell/PullRequestListRows";

import {
  createRowReadAhead,
  formatRowReadAhead,
  type RowReadAhead,
  takeRowReadAhead,
} from "./rowReadAhead";

const subscribeVisibility = (onChange: () => void) => {
  document.addEventListener("visibilitychange", onChange);
  return () => document.removeEventListener("visibilitychange", onChange);
};
const documentVisible = () => document.visibilityState === "visible";

/**
 * Whether `entry`'s Changes may be read ahead: an open GitHub PR whose own read gave its head.
 * A row still reading its PR reads nothing ahead; the next rest on it, once read, may.
 */
export function rowReadsAhead(entry: PullRequestListEntry | undefined): boolean {
  if (!entry || entry.offline) return false;
  if ((entry.association.provider ?? "github") !== "github") return false;
  const pr = entry.pr;
  if (entry.status !== "ready" || !pr) return false;
  return pr.state?.toUpperCase() === "OPEN" && !!pr.head_sha && !!pr.base_sha;
}

/**
 * The list's read-ahead of its rows, or null where none runs: with Pull Requests v2 on, while
 * the window shows and the session's host can answer. Only the session's own rows read ahead; a
 * sub-agent's row reads through its own session, under keys its page may not share.
 */
export function usePullRequestRowReadAhead({
  conversationId,
  entryFor,
  ownRow,
  hostAvailable,
}: {
  conversationId: string;
  entryFor: (url: string) => PullRequestListEntry | undefined;
  /** Whether the viewed session links `url` itself. */
  ownRow: (url: string) => boolean;
  hostAvailable: boolean;
}): RowReadAhead | null {
  const visible = useSyncExternalStore(subscribeVisibility, documentVisible, () => false);
  const enabled = usePullRequestsV2() && visible && hostAvailable;
  const queryClient = useQueryClient();
  const context = usePullRequestQueryContext(conversationId);
  // The latest of each, for a rest that lasts past the render it began in.
  const latest = useRef({ enabled, context, entryFor, ownRow });
  latest.current = { enabled, context, entryFor, ownRow };

  const readAhead = useMemo(() => {
    return createRowReadAhead({
      setTimer: (work, ms) => {
        const handle = setTimeout(work, ms);
        return () => clearTimeout(handle);
      },
      start: (url, trigger) => {
        const now = latest.current;
        const entry = now.entryFor(url);
        if (!now.enabled || !now.ownRow(url) || !rowReadsAhead(entry)) return null;
        const readSession = pullRequestReadSessionOf({
          conversationId: now.context.conversationId,
          prUrl: url,
          sessionFree: now.context.sessionFree,
        });
        if (!readSession) return null;
        const holdKey = stackWarmupHostOf(now.context, url);
        const { head_sha: head, base_sha: base } = entry!.pr!;
        // Asked again as each read is sent: a row unlinked, closed or pushed to since is dropped.
        const admit = () => {
          const later = latest.current;
          const row = later.entryFor(url);
          return (
            later.enabled &&
            later.ownRow(url) &&
            rowReadsAhead(row) &&
            row!.pr!.head_sha === head &&
            row!.pr!.base_sha === base
          );
        };
        const wanted = changesReadsAhead(queryClient, {
          member: url,
          rank: 0,
          holdKey,
          readSession,
          revision: pullRequestPatchRevision(entry!.pr),
          admit,
        }).filter((read) => !read.settled());
        if (wanted.length === 0) return null;
        // While the host is held after a failure nothing would be sent, so the allowance is kept.
        if (hostReadAheadHolds.heldUntil(holdKey) !== null) {
          console.info(formatRowReadAhead({ trigger, outcome: "held", reads: 0 }));
          return null;
        }
        if (!takeRowReadAhead(Date.now())) {
          console.info(formatRowReadAhead({ trigger, outcome: "capped", reads: 0 }));
          return null;
        }
        console.info(formatRowReadAhead({ trigger, outcome: "started", reads: wanted.length }));
        // The host's queue paces these with the stacks it reads ahead, and holds them all after a failure.
        const queue = stackWarmupQueueFor(holdKey);
        const owner = {};
        queue.submit(owner, wanted);
        // Letting go drops what hasn't been sent; a read already out finishes and stays cached.
        return () => queue.release(owner);
      },
    });
  }, [queryClient]);

  // Hiding the window, the host going away or leaving the list ends what a row reads ahead.
  useEffect(() => {
    if (!enabled) readAhead.endAll();
  }, [enabled, readAhead]);
  useEffect(() => () => readAhead.endAll(), [readAhead]);
  return enabled ? readAhead : null;
}

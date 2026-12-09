import { type QueryClient, QueryObserver } from "@tanstack/react-query";

import { keepReadThroughHandOff } from "@/hooks/pullRequestReadPriority";
import { pullRequestReadKey, pullRequestReads } from "@/hooks/pullRequestReadQueue";
import { isSessionPullRequestRead } from "@/lib/pullRequestRecord";

/** The longest a hand-off holds a read that no view takes over. */
export const PULL_REQUEST_HAND_OFF_HOLD_MS = 30_000;

/**
 * Keep `session`'s unsettled reads of `prUrl` running while the next view takes them over, at
 * the front of the host's queue; each is let go once it settles, or after `holdMs`.
 *
 * @returns Lets go of every read still held.
 */
export function holdPullRequestReads(
  client: QueryClient,
  session: string,
  prUrl: string,
  holdMs = PULL_REQUEST_HAND_OFF_HOLD_MS,
): () => void {
  const reads = client.getQueryCache().findAll({
    // A paused read, waiting to retry or for the network, is cancelled the same way.
    predicate: (query) =>
      query.state.fetchStatus !== "idle" &&
      isSessionPullRequestRead(query.queryKey, session, prUrl),
  });
  if (reads.length === 0) return () => {};
  // Ahead of the queue instead of read again, which would cancel what's already been sent.
  const releasePlace = pullRequestReads.prioritize(pullRequestReadKey(session, prUrl));
  let holding = reads.length;
  const releases = reads.map((query) => {
    // The query's own options, so holding it changes nothing but who observes it.
    const holder = new QueryObserver(client, {
      ...query.options,
      queryKey: query.queryKey,
      enabled: false,
      notifyOnChangeProps: ["fetchStatus"],
    });
    const releaseRead = keepReadThroughHandOff(query.queryKey);
    let unsubscribe: (() => void) | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    let released = false;
    const release = () => {
      if (released) return;
      released = true;
      clearTimeout(timer);
      unsubscribe?.();
      unsubscribe = undefined;
      releaseRead();
      holding -= 1;
      if (holding === 0) releasePlace();
    };
    unsubscribe = holder.subscribe((result) => {
      if (result.fetchStatus === "idle") release();
    });
    timer = setTimeout(release, holdMs);
    if (holder.getCurrentResult().fetchStatus === "idle") release();
    return release;
  });
  return () => {
    for (const release of releases) release();
  };
}

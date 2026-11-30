import { type QueryClient, QueryObserver } from "@tanstack/react-query";

import { isSessionPullRequestRead } from "@/lib/pullRequestRecord";

/** The longest a hand-off holds a read that no view takes over. */
export const PULL_REQUEST_HAND_OFF_HOLD_MS = 30_000;

/**
 * Keeps `prUrl`'s reads in flight alive while one view hands the PR to the next, as a list row
 * opening the PR's page in its place does: the last observer leaving would cancel them, and the
 * page would send them again. Only `session`'s reads of the PR are held, the ones the page reads
 * it through. Each read is released once it settles, or after `holdMs`.
 *
 * @returns Releases every read still held.
 */
export function holdPullRequestReads(
  client: QueryClient,
  session: string,
  prUrl: string,
  holdMs = PULL_REQUEST_HAND_OFF_HOLD_MS,
): () => void {
  const reads = client.getQueryCache().findAll({
    predicate: (query) =>
      query.state.fetchStatus === "fetching" &&
      isSessionPullRequestRead(query.queryKey, session, prUrl),
  });
  const releases = reads.map((query) => {
    // The query's own options, so holding it changes nothing but who observes it.
    const holder = new QueryObserver(client, {
      ...query.options,
      queryKey: query.queryKey,
      enabled: false,
      notifyOnChangeProps: ["fetchStatus"],
    });
    let unsubscribe: (() => void) | undefined;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const release = () => {
      clearTimeout(timer);
      unsubscribe?.();
      unsubscribe = undefined;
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

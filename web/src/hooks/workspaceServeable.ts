// Whether a session's workspace can serve reads, and what reads again once it can.
import type { Query, QueryClient } from "@tanstack/react-query";
import { isLastingRefusal } from "@/lib/queryRetry";

/**
 * Whether the workspace can be served, from its runner and host liveness.
 *
 * `false` only when we *know* neither source can answer: the runner is
 * offline AND the host is offline or not host-bound. While either liveness
 * is still unknown the read is allowed to fire — an offline runner with a
 * live host is served over the host tunnel. While host liveness is still
 * `undefined` (e.g. a stream push flipped the runner before host resolved),
 * stay unknown so the query fires — the host may serve it.
 *
 * @returns `false` to disable the query, or `true`/`undefined` (unknown) to let it run.
 */
export function workspaceServeable(
  runnerOnline: boolean | undefined,
  hostOnline: boolean | null | undefined,
): boolean | undefined {
  if (runnerOnline !== false) return runnerOnline; // online or unknown → serve
  if (hostOnline === undefined) return undefined;
  return hostOnline === true;
}

const FILE_CONTENT_KEY = "file-content";

/** The key every one of a session's file reads starts with, before its path. */
export function sessionFileContentKey(sessionId: string): string[] {
  return [FILE_CONTENT_KEY, sessionId];
}

const neverLoaded = (query: Query) => query.state.data === undefined;
// A host coming back can't fix a refusal such as a missing file, so that isn't read again.
const failedToLoad = (query: Query) =>
  neverLoaded(query) && query.state.status === "error" && !isLastingRefusal(query.state.error);

/**
 * For each on-screen file of `sessionIds` that hadn't loaded when its workspace
 * became known to serve: once any read still out settles, one that failed reads
 * once more. Files opened later aren't included. After an offline spell this
 * isn't needed: re-enabling the query is the read.
 */
export function readFailedFilesAgain(
  queryClient: QueryClient,
  sessionIds: ReadonlySet<string>,
): void {
  const atReturn = new Set(
    queryClient.getQueryCache().findAll({
      queryKey: [FILE_CONTENT_KEY],
      type: "active",
      predicate: (query) => sessionIds.has(query.queryKey[1] as string) && neverLoaded(query),
    }),
  );
  if (atReturn.size === 0) return;
  void Promise.allSettled([...atReturn].map((query) => query.promise)).then(() =>
    queryClient.refetchQueries({
      type: "active",
      predicate: (query) => atReturn.has(query) && failedToLoad(query),
    }),
  );
}

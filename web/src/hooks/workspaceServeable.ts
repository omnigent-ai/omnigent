// Whether a session's workspace can serve reads, and what reads again once it can.
import { noop, type Query, type QueryClient } from "@tanstack/react-query";
import { isLastingRefusal } from "@/lib/queryRetry";

/**
 * Whether the workspace can be served, from its runner and host liveness: `false`
 * only when the runner is offline and the host is offline or not host-bound.
 * Unknown liveness permits reads because a live host can serve them over its tunnel.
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
 * For each open file of `sessionIds` (a mounted viewer, even in a hidden tab) that
 * hadn't loaded when its workspace became known to serve: once its own read still
 * out settles, if any, a failed one reads once more. Files opened later aren't
 * included. After an offline spell this isn't needed: re-enabling the query is the read.
 */
export function readFailedFilesAgain(
  queryClient: QueryClient,
  sessionIds: ReadonlySet<string>,
): void {
  const atReturn = queryClient.getQueryCache().findAll({
    queryKey: [FILE_CONTENT_KEY],
    type: "active",
    predicate: (query) => sessionIds.has(query.queryKey[1] as string) && neverLoaded(query),
  });
  for (const query of atReturn) {
    void Promise.allSettled([query.promise]).then(() => {
      if (failedToLoad(query) && query.isActive()) query.fetch().catch(noop);
    });
  }
}

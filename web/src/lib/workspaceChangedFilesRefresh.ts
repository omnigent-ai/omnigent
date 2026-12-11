import type { QueryClient } from "@tanstack/react-query";

/** Sessions whose changed-files list reads again once the read in flight lands. */
const readAgainAfterInFlight = new WeakMap<QueryClient, Set<string>>();

/**
 * Refetch a session's changed-files list without cancelling a read already in flight.
 *
 * Cancelling saves nothing: the runner finishes the scan behind that read anyway, and a
 * replacement read waits for it before running its own. The in-flight read may predate
 * the change, so one more read follows once it lands. A first read, before the list has
 * any data, is left alone as before: TanStack never cancels it.
 */
export function refreshWorkspaceChangedFiles(
  queryClient: QueryClient | null | undefined,
  sessionId: string,
): void {
  if (!queryClient) return;
  const queryKey = ["workspace-changed-files", sessionId];
  const state = queryClient.getQueryState(queryKey);
  if (state?.fetchStatus !== "fetching" || state.data === undefined) {
    void queryClient.invalidateQueries({ queryKey });
    return;
  }
  let pending = readAgainAfterInFlight.get(queryClient);
  if (!pending) {
    pending = new Set();
    readAgainAfterInFlight.set(queryClient, pending);
  }
  if (pending.has(sessionId)) return;
  pending.add(sessionId);
  const readAgain = pending;
  void queryClient.invalidateQueries({ queryKey }, { cancelRefetch: false }).finally(() => {
    readAgain.delete(sessionId);
    // A read that started since the in-flight one landed also started after the change.
    if (queryClient.getQueryState(queryKey)?.fetchStatus === "fetching") return;
    void queryClient.invalidateQueries({ queryKey });
  });
}

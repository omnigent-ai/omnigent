// TanStack Query hook for the filesystem file-diff endpoint:
// `GET /v1/sessions/{sessionId}/resources/environments/{environmentId}/diff/{path}`.
//
// Returns `before` (content at first observed modification) and `after`
// (current content) as strings — either may be null:
//   before=null → new file, or unavailable original when baseline_state is unknown
//   after=null  → deleted file
//
// Requested diffs can start while the changed-files list is loading. Known
// unchanged files and unavailable workspaces keep the query disabled.

import { useEffect, useRef } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { authenticatedFetch } from "@/lib/identity";
import { clientRetryAllows } from "@/lib/queryRetry";
import { ApiError, apiErrorFromResponse } from "@/lib/sessionsApi";
import { isTempConvId } from "@/lib/tempConversationId";
import {
  useWorkspaceChangedFiles,
  useWorkspaceEnvironment,
  useWorkspaceServeable,
} from "@/hooks/useWorkspaceChangedFiles";

// The primary workspace environment is always "default".
const DEFAULT_ENVIRONMENT_ID = "default";

// The 502 details the server's runner proxy (`_proxy_get_to_runner`) sends for no runner, no
// answer, or an answer without a reason; another attempt may clear them.
const RUNNER_TRANSPORT_FAILURES = new Set([
  "no runner available for resource access",
  "runner resource endpoint unavailable",
  "runner resource endpoint failed",
  "runner resource endpoint returned invalid JSON",
  "runner resource endpoint returned non-object JSON",
]);

/** Whether a 502 relays the workspace's own failure, such as a git timeout, not a proxy's. */
function isRelayedWorkspaceFailure(error: ApiError): boolean {
  // A gateway's 502 carries no server detail, so its message is still the status line.
  const gatewayFailure = error.message === "502" || error.message.startsWith("502 ");
  return error.status === 502 && !gatewayFailure && !RUNNER_TRANSPORT_FAILURES.has(error.message);
}

export interface FileDiffResponse {
  object: "session.environment.filesystem.file_diff";
  path: string;
  /** Original content, or null for new files and unavailable originals. */
  before: string | null;
  baseline_state?: "unknown";
  /** Current file content, or null for deleted files. */
  after: string | null;
  /**
   * Client-side: when this request started (`Date.now()`). The content is at
   * least as new as this moment, unlike the cache's response-arrival time.
   */
  requestedAt?: number;
}

/** Fetch one file's before/after content. Throws with the server's reason on failure. */
export async function fetchFileDiff(
  conversationId: string,
  path: string,
  signal?: AbortSignal,
): Promise<FileDiffResponse> {
  // Encode each path segment individually so slashes remain structural.
  const encodedPath = path.split("/").map(encodeURIComponent).join("/");
  const url =
    `/v1/sessions/${encodeURIComponent(conversationId)}` +
    `/resources/environments/${DEFAULT_ENVIRONMENT_ID}/diff/${encodedPath}`;
  const requestedAt = Date.now();
  const res = await authenticatedFetch(url, signal ? { signal } : undefined);
  if (!res.ok) throw await apiErrorFromResponse(res);
  return { ...((await res.json()) as FileDiffResponse), requestedAt };
}

/** The query key a file's diff is cached under, shared by every diff surface. */
export function fileDiffQueryKey(conversationId: string | undefined, path: string | null) {
  return ["file-diff", conversationId, path] as const;
}

/**
 * Fetch before/after diff content for a changed workspace file.
 *
 * Disabled (no request made) when:
 * - `conversationId` or `path` is missing, or the session id is temporary
 * - neither the runner nor host can serve the workspace
 * - the file is known unchanged (or discovery is pending without a request)
 */
export function useFileDiff(
  conversationId: string | undefined,
  path: string | null,
  options: { requested?: boolean } = {},
) {
  const serveable = useWorkspaceServeable(conversationId);
  const changedFiles = useWorkspaceChangedFiles(conversationId);
  const queryClient = useQueryClient();
  const previousUpdate = useRef(changedFiles.dataUpdatedAt);
  useEffect(() => {
    const previous = previousUpdate.current;
    previousUpdate.current = changedFiles.dataUpdatedAt;
    if (previous !== changedFiles.dataUpdatedAt && changedFiles.isSuccess && path) {
      void queryClient.invalidateQueries({
        queryKey: fileDiffQueryKey(conversationId, path),
        exact: true,
        // The list's first load reloads only a diff that failed while it was loading.
        predicate: (query) => previous > 0 || query.state.status === "error",
      });
    }
  }, [changedFiles.dataUpdatedAt, changedFiles.isSuccess, conversationId, path, queryClient]);
  const environment = useWorkspaceEnvironment(conversationId);
  const isInChangedFiles = changedFiles.data?.data.some((f) => f.path === path) ?? false;

  const clientRetry = queryClient.getDefaultOptions().queries?.retry;
  const requestedBeforeDiscovery =
    options.requested && changedFiles.data === undefined && !changedFiles.isError;

  return useQuery({
    queryKey: fileDiffQueryKey(conversationId, path),
    queryFn: () => fetchFileDiff(conversationId!, path!),
    enabled:
      !!conversationId &&
      !isTempConvId(conversationId) &&
      !!path &&
      serveable !== false &&
      environment.data?.available !== false &&
      (isInChangedFiles || !!requestedBeforeDiscovery),
    retry: (failureCount: number, error: Error) => {
      if (error instanceof ApiError) {
        // Changes shows this failure at once; the diff reloads when Changes next succeeds.
        if (isRelayedWorkspaceFailure(error)) return false;
        // An old diff link may point to a now-unchanged file; don't retry its expected 404.
        if (requestedBeforeDiscovery && error.status === 404) return false;
      }
      return clientRetryAllows(clientRetry, failureCount, error);
    },
    staleTime: 5_000,
  });
}

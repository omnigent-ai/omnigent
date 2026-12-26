import { useQuery, useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useEffect } from "react";

import { authenticatedFetch } from "@/lib/identity";
import type { HostWorktree } from "@/hooks/useHostWorktrees";
import { useSessionActive, useTrailingInvalidate } from "@/hooks/useWorkspaceChangedFiles";

/**
 * Discriminated worktree-list outcome for a session's workspace.
 *
 * Both host and session probes recognize only explicit not-a-repo errors.
 * Session status reports every other failure as `unknown` rather than
 * rejecting the query, so the status bar never mislabels a failed probe.
 */
export type SessionWorktreesResult =
  | { status: "ok"; worktrees: HostWorktree[] }
  | { status: "not_git" }
  // `denied`: only the host's owner may list its worktrees, so asking again won't help.
  | { status: "unknown"; denied?: true };

interface HostWorktreesResponse {
  object: string;
  data: HostWorktree[];
}

async function fetchSessionWorktrees(
  hostId: string,
  repoPath: string,
): Promise<SessionWorktreesResult> {
  const params = new URLSearchParams({ path: repoPath });
  const res = await authenticatedFetch(
    `/v1/hosts/${encodeURIComponent(hostId)}/worktrees?${params.toString()}`,
  );
  if (res.ok) {
    const body = (await res.json()) as HostWorktreesResponse;
    return { status: "ok", worktrees: body.data };
  }
  if (res.status === 400) {
    // 400 covers both "not a git repository" and other git failures. Classify
    // not_git only on the explicit message; any other failure stays unknown.
    const text = await res.text().catch(() => "");
    return /not a git (?:repo|repository)/i.test(text)
      ? { status: "not_git" }
      : { status: "unknown" };
  }
  // Not the host's owner (403): still no claim about the repo, but it won't change.
  if (res.status === 403) return { status: "unknown", denied: true };
  // Host offline (409), missing (404), server error — genuinely unknown, never
  // a claim about the repo.
  return { status: "unknown" };
}

const SESSION_WORKTREES_KEY = "session-git-worktrees";
const refreshedSessions = new WeakMap<QueryClient, Set<string>>();

// The first reader can supersede a pre-turn refetch. Other readers in the same
// effect batch must not restart the fresh request it just sent.
function refreshSessionWorktrees(client: QueryClient, sessionId: string): void {
  let refreshed = refreshedSessions.get(client);
  if (!refreshed) {
    refreshed = new Set();
    refreshedSessions.set(client, refreshed);
    queueMicrotask(() => refreshedSessions.delete(client));
  }
  if (refreshed.has(sessionId)) return;
  refreshed.add(sessionId);
  void client.invalidateQueries({ queryKey: [SESSION_WORKTREES_KEY, sessionId] });
}

/**
 * Live git worktrees for a session's workspace, preserving the not-a-repo
 * reason and refreshing at turn boundaries.
 *
 * No `placeholderData`: on a host/workspace switch the query must report
 * `undefined` (→ loading) rather than advertise the previous workspace's
 * worktrees as the new one's. A trailing invalidate refetches when the session
 * goes active → idle, so a branch the agent switched to during the turn is
 * picked up without a manual refresh.
 *
 * @param sessionId - Session id, for the turn-end invalidate (`null` disables it).
 * @param hostId - Host the workspace lives on (`null` disables the query).
 * @param workspace - Absolute workspace path (`null`/empty disables the query).
 */
export function useSessionWorktrees(
  sessionId: string | null | undefined,
  hostId: string | null | undefined,
  workspace: string | null | undefined,
) {
  const client = useQueryClient();
  const active = useSessionActive(sessionId ?? undefined);
  useEffect(() => {
    // A new turn can start before the previous effect batch's microtask runs.
    if (active && sessionId) refreshedSessions.get(client)?.delete(sessionId);
  }, [active, client, sessionId]);
  useTrailingInvalidate(sessionId ?? undefined, active, refreshSessionWorktrees);
  return useQuery({
    // sessionId leads the key so the trailing invalidate (prefix match) hits it;
    // hostId + workspace are part of the key so a switch is a fresh entry.
    queryKey: [SESSION_WORKTREES_KEY, sessionId ?? null, hostId ?? null, workspace ?? null],
    queryFn: () => fetchSessionWorktrees(hostId as string, workspace as string),
    enabled: !!hostId && !!workspace,
    staleTime: 5_000,
  });
}

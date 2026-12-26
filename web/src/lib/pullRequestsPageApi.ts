// The Pull requests page: every PR linked to a session the viewer owns or that is
// shared with them, each with the sessions that link it (`GET /v1/pull-requests`).

import { ApiError, apiErrorFromResponse } from "@/lib/apiError";
import { authenticatedFetch } from "@/lib/identity";

export type PullRequestsPageSessionStatus = "idle" | "running" | "failed";

export interface PullRequestsPageSession {
  id: string;
  title: string | null;
  status: PullRequestsPageSessionStatus | (string & {});
  /** Epoch seconds, as a session list row's. */
  updated_at: number;
  archived: boolean;
  /** Epoch seconds the host stopped the run; null when it wasn't interrupted or has resumed. */
  run_interrupted_at: number | null;
  relationship: string | null;
  runner_online: boolean | null;
  host_online: boolean | null;
}

export interface PullRequestsPageItem {
  url: string;
  provider: string | null;
  host: string | null;
  repository: string | null;
  number: number | null;
  title: string | null;
  /** Null while no host has reported the PR's state. */
  state: "OPEN" | "MERGED" | "CLOSED" | null;
  is_draft: boolean;
  /** Epoch seconds the stored state was read, or null. */
  state_checked_at: number | null;
  /** Epoch seconds of the PR's latest activity in any listed session. */
  last_seen_at: number | null;
  sessions: PullRequestsPageSession[];
}

export interface PullRequestsPageResponse {
  data: PullRequestsPageItem[];
  /** Pass as `after` for the next page; null once no sessions are left. */
  next_cursor: string | null;
  /** The server asked hosts to re-read the state of at least one listed session's PRs. */
  refresh_pending: boolean;
}

/** Sessions the server walks per page; a page can still list fewer, even none. */
export const PULL_REQUESTS_PAGE_SIZE = 50;

export async function listPullRequestsPage(
  request: { includeArchived: boolean; after: string | null },
  signal?: AbortSignal,
): Promise<PullRequestsPageResponse> {
  const params = new URLSearchParams({ limit: String(PULL_REQUESTS_PAGE_SIZE) });
  if (request.includeArchived) params.set("include_archived", "true");
  if (request.after !== null) params.set("after", request.after);
  const res = await authenticatedFetch(`/v1/pull-requests?${params}`, { signal });
  if (!res.ok) throw await apiErrorFromResponse(res);
  const body = (await res.json()) as Partial<PullRequestsPageResponse>;
  return {
    data: Array.isArray(body.data) ? body.data : [],
    next_cursor:
      typeof body.next_cursor === "string" && body.next_cursor !== "" ? body.next_cursor : null,
    refresh_pending: body.refresh_pending === true,
  };
}

/** 404 means the server lacks the route or the flag is off; 501 means it can't serve it. */
export function isPullRequestsPageUnsupported(error: unknown): boolean {
  return error instanceof ApiError && (error.status === 404 || error.status === 501);
}

/** Only a server error or a lost connection may answer differently the next time. */
export function retryPullRequestsPage(failureCount: number, error: unknown): boolean {
  const answered = error instanceof ApiError && (error.status < 500 || error.status === 501);
  return failureCount < 3 && !answered;
}

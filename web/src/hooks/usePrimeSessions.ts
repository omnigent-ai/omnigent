import { useQuery } from "@tanstack/react-query";
import { authenticatedFetch } from "@/lib/identity";
import { apiErrorFromResponse, createSession } from "@/lib/sessionsApi";

export type PrimeSessionStatus = "running" | "idle" | "inactive";
export type PrimeSessionFilterStatus = "all" | PrimeSessionStatus;

export interface PrimeSessionCounts {
  running: number;
  idle: number;
  inactive: number;
  total: number;
}

export interface PrimeSessionSummary {
  session_id: string;
  active_session_id: string | null;
  name: string | null;
  first_message: string | null;
  cwd: string | null;
  status: PrimeSessionStatus;
  is_live: boolean;
  lifecycle: string;
  activity: string;
  model: string | null;
  message_count: number;
  tool_use_count: number;
  cost: number | null;
  created_at: string | null;
  modified_at: string | null;
  attached_clients: number;
  omnigent_session_id: string | null;
}

export interface PrimeSessionsResponse {
  host_id: string;
  counts: PrimeSessionCounts;
  sessions: PrimeSessionSummary[];
  total_filtered: number;
  has_more: boolean;
}

export interface FetchPrimeSessionsOptions {
  status?: PrimeSessionFilterStatus;
  q?: string;
  limit?: number;
  offset?: number;
  refresh?: boolean;
  signal?: AbortSignal;
}

export async function fetchPrimeSessions(
  hostId: string,
  options: FetchPrimeSessionsOptions = {},
): Promise<PrimeSessionsResponse> {
  const params = new URLSearchParams();
  if (options.status && options.status !== "all") params.set("status", options.status);
  if (options.q?.trim()) params.set("q", options.q.trim());
  if (options.limit !== undefined) params.set("limit", String(options.limit));
  if (options.offset !== undefined && options.offset > 0) {
    params.set("offset", String(options.offset));
  }
  if (options.refresh) params.set("refresh", "true");
  const qs = params.toString();
  const url = `/v1/hosts/${encodeURIComponent(hostId)}/prime-sessions${qs ? `?${qs}` : ""}`;
  const res = await authenticatedFetch(url, options.signal ? { signal: options.signal } : undefined);
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as PrimeSessionsResponse;
}

export function usePrimeSessions({
  hostId,
  status = "all",
  q = "",
  limit = 50,
  offset = 0,
  enabled = true,
}: {
  hostId: string | null;
  status?: PrimeSessionFilterStatus;
  q?: string;
  limit?: number;
  offset?: number;
  enabled?: boolean;
}) {
  return useQuery({
    queryKey: ["prime-sessions", hostId, status, q.trim(), limit, offset],
    queryFn: ({ signal }) => {
      if (!hostId) throw new Error("No host selected");
      return fetchPrimeSessions(hostId, { status, q, limit, offset, signal });
    },
    enabled: enabled && Boolean(hostId),
    staleTime: 5_000,
    placeholderData: (prev) => prev,
  });
}

export async function openPrimeSessionInOmnigent(
  session: PrimeSessionSummary,
  options: { hostId: string; primeAgentId: string },
): Promise<{ sessionId: string; created: boolean }> {
  if (session.omnigent_session_id) {
    return { sessionId: session.omnigent_session_id, created: false };
  }
  const titleCandidate = (session.name || session.first_message || "").trim();
  const title = titleCandidate ? titleCandidate.slice(0, 120) : `Prime ${session.session_id.slice(0, 8)}`;
  const terminalLaunchArgs =
    session.is_live && session.active_session_id
      ? ["attach", session.active_session_id]
      : ["--resume", session.session_id];
  const created = await createSession(options.primeAgentId, [], {
    title,
    hostId: options.hostId,
    workspace: session.cwd ?? undefined,
    terminalLaunchArgs,
    labels: {
      "omnigent.ui": "terminal",
      "omnigent.wrapper": "prime-native-ui",
    },
  });
  return { sessionId: created.id, created: true };
}

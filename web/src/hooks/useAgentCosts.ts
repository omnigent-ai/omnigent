import {
  focusManager,
  isCancelledError,
  useQuery,
  type Query,
  type QueryClient,
  type QueryKey,
} from "@tanstack/react-query";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { formatSessionCostUsd } from "@/lib/formatCost";
import { authenticatedFetch } from "@/lib/identity";
import { isTempConvId } from "@/lib/tempConversationId";
import { rateLimitRemainingMs, rateLimitWaitMs } from "@/lib/throttleWindow";
import { isStaleCursorResponse, useChildSessions } from "./useChildSessions";

interface AgentCostPageWire {
  data: { id: string; cost_usd?: number | null; estimated_cost_usd?: number | null }[];
  last_id?: string | null;
  has_more?: boolean;
}

/** Display cost of one agent: its total including sub-agents, or a parent estimate. */
export interface AgentCost {
  costUsd: number | null;
  /** A parent-reported transcript estimate that the parent's total already includes. */
  estimated: boolean;
}

/** Agent costs keyed by session id. */
export type AgentCosts = Map<string, AgentCost>;

const AGENT_COSTS_QUERY_PREFIX = ["agent_costs"] as const;
const AGENT_COSTS_POLL_MS = 15_000;
const AGENT_COSTS_PAGE_SIZE = "1000";
const AGENT_COSTS_REFRESH_MS = 2_000;

async function fetchAgentCostPages(
  sessionId: string,
  after: string | null,
  costs: AgentCosts,
  restarted: boolean,
  startPage: () => AbortSignal,
): Promise<AgentCosts | null> {
  const signal = startPage();
  const params = new URLSearchParams({ limit: AGENT_COSTS_PAGE_SIZE });
  if (after !== null) params.set("after", after);
  const res = await authenticatedFetch(
    `/v1/sessions/${encodeURIComponent(sessionId)}/agent_costs?${params.toString()}`,
    { signal },
  );
  // Servers without the route answer with the same 404 envelope as a missing session.
  if (res.status === 404 && after === null) return null;
  // The tree changed between pages: walk it again once.
  if (after !== null && !restarted && (await isStaleCursorResponse(res))) {
    return fetchAgentCostPages(sessionId, null, new Map(), true, startPage);
  }
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  const page = (await res.json()) as AgentCostPageWire;
  for (const row of page.data) {
    const estimated = row.cost_usd == null && typeof row.estimated_cost_usd === "number";
    costs.set(row.id, {
      costUsd: estimated ? (row.estimated_cost_usd ?? null) : (row.cost_usd ?? null),
      estimated,
    });
  }
  return page.has_more && page.last_id
    ? fetchAgentCostPages(sessionId, page.last_id, costs, restarted, startPage)
    : costs;
}

/**
 * Fetch costs for a session and every sub-agent beneath it.
 * Resolves `null` when the server gives no breakdown (a first-page 404).
 */
export async function fetchAgentCosts(
  sessionId: string,
  signal?: AbortSignal,
): Promise<AgentCosts | null> {
  signal?.throwIfAborted();
  const controller = new AbortController();
  const cancel = () => controller.abort(signal?.reason);
  signal?.addEventListener("abort", cancel, { once: true });
  // A slow tree can span several polling periods. Bound each page, not the whole walk.
  let timer: ReturnType<typeof setTimeout> | undefined;
  const startPage = () => {
    // Embedding transports may deliver buffered pages after cancellation.
    controller.signal.throwIfAborted();
    clearTimeout(timer);
    timer = setTimeout(
      () => controller.abort(new DOMException("Agent cost page timed out", "TimeoutError")),
      AGENT_COSTS_POLL_MS,
    );
    return controller.signal;
  };
  // A host fetcher may not reject on abort. Release the query even in that case.
  const stopped = new Promise<never>((_, reject) => {
    controller.signal.addEventListener("abort", () => reject(controller.signal.reason), {
      once: true,
    });
  });
  try {
    return await Promise.race([
      fetchAgentCostPages(sessionId, null, new Map(), false, startPage),
      stopped,
    ]);
  } finally {
    clearTimeout(timer);
    signal?.removeEventListener("abort", cancel);
  }
}

// Reads started since the latest cost change already cover that change.
const readsSinceChange = new WeakMap<QueryClient, Set<QueryKey>>();
// Only a read already on the wire can owe one follow-up. A read still waiting
// for visibility or a rate limit will pick up all changes when it starts.
const refreshableReads = new WeakSet<QueryKey>();

function waitUntilCostReadAllowed(signal: AbortSignal): Promise<void> {
  return new Promise((resolve, reject) => {
    let timer: ReturnType<typeof setTimeout> | undefined;
    const wake = () => {
      clearTimeout(timer);
      if (!signal.aborted) {
        if (!focusManager.isFocused()) return;
        const delay = rateLimitWaitMs();
        if (delay > 0) {
          timer = setTimeout(wake, delay);
          return;
        }
      }
      unsubscribe();
      signal.removeEventListener("abort", wake);
      if (signal.aborted) reject(signal.reason);
      else resolve();
    };
    const unsubscribe = focusManager.subscribe(wake);
    signal.addEventListener("abort", wake, { once: true });
    wake();
  });
}

async function refreshAgentCosts(query: Query): Promise<void> {
  const read = query.promise;
  if (read && query.state.fetchStatus === "fetching") {
    // Repeated updates must neither restart a slow page walk nor disappear into it.
    if (!refreshableReads.delete(query.queryKey)) return;
    try {
      await read;
    } catch (error) {
      if (isCancelledError(error)) return;
    }
  }
  if (query.promise !== read || query.state.data === null) return;
  query.invalidate();
  if (!query.isActive()) return;
  await query.fetch().catch(() => {
    // The query retains the error for its observers.
  });
}

/**
 * Refetch mounted breakdowns after a cost moved, skipping servers without one.
 * Hiding clears cached costs immediately and cancels older reads.
 * Changes during a read or in a hidden tab need only one catch-up.
 */
export function invalidateAgentCosts(queryClient: QueryClient, hideCost = false): void {
  if (hideCost) {
    void queryClient.cancelQueries({ queryKey: AGENT_COSTS_QUERY_PREFIX });
    queryClient.setQueriesData<AgentCosts | null>(
      { queryKey: AGENT_COSTS_QUERY_PREFIX },
      (costs) => (costs == null ? costs : new Map()),
    );
  }
  const pending = readsSinceChange.get(queryClient);
  if (pending) {
    pending.clear();
    return;
  }
  const started = new Set<QueryKey>();
  readsSinceChange.set(queryClient, started);
  setTimeout(() => {
    readsSinceChange.delete(queryClient);
    const queries = queryClient.getQueryCache().findAll({ queryKey: AGENT_COSTS_QUERY_PREFIX });
    for (const query of queries) {
      // A recovery with cached data can still report the preceding error while fetching.
      const failed = query.state.status === "error" && query.state.fetchStatus === "idle";
      if (started.has(query.queryKey) && !failed) continue;
      void refreshAgentCosts(query);
    }
  }, AGENT_COSTS_REFRESH_MS);
}

/**
 * Agent costs for `sessionId`'s tree when the session overview feature is on.
 * Polls while a direct child works; the chat store invalidates it whenever the
 * shown session total changes. A `null` answer is final.
 */
export function useAgentCosts(sessionId: string | null) {
  const enabled = isFeatureEnabled(useServerInfo(), "session_overview");
  const id = enabled && sessionId !== null && !isTempConvId(sessionId) ? sessionId : null;
  // Cached child lists stay live: SessionUpdatesProvider watches each listed child.
  const { children } = useChildSessions(id);
  const working = children.some((child) => child.busy);
  return useQuery({
    queryKey: [...AGENT_COSTS_QUERY_PREFIX, id],
    queryFn: async ({ signal, client, queryKey }) => {
      refreshableReads.delete(queryKey);
      if (!focusManager.isFocused() || rateLimitRemainingMs() > 0) {
        await waitUntilCostReadAllowed(signal);
      }
      readsSinceChange.get(client)?.add(queryKey);
      refreshableReads.add(queryKey);
      return fetchAgentCosts(id as string, signal);
    },
    enabled: id !== null,
    retry: false,
    staleTime: (query) => (query.state.data === null ? Infinity : 0),
    refetchInterval: (query) =>
      working && query.state.data !== null ? AGENT_COSTS_POLL_MS : false,
  });
}

/** Short cost label, e.g. `"$0.42"`, `"~$0.10"` for an estimate, `null` when unknown. */
export function agentCostLabel(cost: AgentCost | undefined): string | null {
  if (typeof cost?.costUsd !== "number") return null;
  return `${cost.estimated ? "~" : ""}${formatSessionCostUsd(cost.costUsd)}`;
}

import {
  useMutation,
  useMutationState,
  useQuery,
  useQueryClient,
  type QueryClient,
  type UseQueryResult,
} from "@tanstack/react-query";
import { useCallback, useEffect, useLayoutEffect, useRef } from "react";
import { useSessionUpdatesConnected } from "@/hooks/useSessionUpdatesConnected";
import { reducedUiPollingEnabled } from "@/lib/capabilities";
import { authenticatedFetch, waitUnlessAborted } from "@/lib/identity";
import { getOmnigentPollIntervals, getOmnigentServerIdentity } from "@/lib/host";
import { harnessAccountKey } from "@/lib/nativeHarnessModes";
import { ApiError, apiErrorFromResponse } from "@/lib/sessionsApi";
import { rateLimitWaitMs } from "@/lib/throttleWindow";
import type { NativeModelOption } from "@/lib/types";

export interface HostDiskStatus {
  level: "normal" | "low" | "critical";
  checked_at: number;
  volumes: {
    path: string;
    free_bytes: number;
    total_bytes: number;
    level: "normal" | "low" | "critical";
  }[];
}

export interface Host {
  host_id: string;
  name: string;
  owner: string;
  status: "online" | "offline";
  /** Absent on older servers; null until a connected host reports disk usage. */
  disk_status?: HostDiskStatus | null;
  /** Browser receipt time for disk reports; client cache metadata, not an API field. */
  diskStatusReceivedAt?: number;
  /**
   * Sandbox provider backing a server-managed host (e.g. "modal");
   * null for user-connected hosts. Optional because older servers
   * omit the field entirely.
   */
  sandbox_provider?: string | null;
  /**
   * Per-harness readiness reported by the host's last connect, e.g.
   * `{"claude-sdk": true, "codex": "needs-auth"}`. `null`/absent means the
   * host has never reported it (older host build) — unknown, never
   * "nothing configured".
   */
  configured_harnesses?: Record<string, boolean | string> | null;
  workspace_file_mentions?: Record<string, boolean> | null;
  /** Non-secret account metadata reported by newer hosts. */
  harness_accounts?: Record<string, HarnessAccount> | null;
  /** Whether this connected host supports on-demand account probes. */
  harness_accounts_supported?: boolean;
  /** Whether this connected host supports the interactive login/logout routes. */
  harness_login_supported?: boolean;
  /**
   * Whether this host's runners accept session messages over 8,000 characters.
   * False when the server can't confirm it; absent from older servers.
   */
  long_session_messages_supported?: boolean;
  /**
   * Whether each harness family's launch on this host resolves an
   * AI-Gateway-backed inference config, e.g. `{"claude-native": true,
   * "codex": false}`. Smart Routing's apply layer only works on gateway-backed
   * inference. `null`/absent (or a missing key) means unknown — an older host
   * or server — and must not gate anything away; only an explicit `false` does.
   */
  gateway_inference?: Record<string, boolean> | null;
}

export interface HarnessAccountProvider {
  id: string;
  label: string;
  auth_type: string;
}

export interface HarnessAccount {
  kind: "none" | "chatgpt" | "api_key" | "subscription" | "providers" | "unknown";
  email?: string;
  org?: string;
  plan?: string;
  providers?: HarnessAccountProvider[];
  expired?: boolean;
}

interface HostsResponse {
  hosts: Host[];
}

export async function fetchHosts(
  includeSandbox: boolean,
  sourceHostId?: string | null,
  signal?: AbortSignal,
): Promise<Host[]> {
  const res = await authenticatedFetch("/v1/hosts", signal ? { signal } : undefined);
  if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
  const body = (await res.json()) as HostsResponse;
  const receivedAt = Date.now();
  const hosts = body.hosts.map((host) =>
    host.disk_status ? { ...host, diskStatusReceivedAt: receivedAt } : host,
  );
  return includeSandbox ? hosts : withoutSandboxHosts(hosts, sourceHostId);
}

// Hide server-managed sandbox hosts from every host picker: they
// are launch targets the server creates on demand (and relaunches
// at will), not user-connectable machines, so offering them as
// manual targets is misleading. Hosts from older servers lack the
// field and are kept. `includeSandbox` opts a caller (the chat-header
// HostBadge) back into seeing them so it can label sandbox sessions.
export function withoutSandboxHosts(hosts: Host[], sourceHostId?: string | null): Host[] {
  return hosts.filter((h) => !h.sandbox_provider || h.host_id === sourceHostId);
}

/** The one cache entry every `useHosts` consumer reads: the unfiltered host list. */
const HOSTS_QUERY_KEY = ["hosts", { includeSandbox: true }] as const;
const CONNECTED_HOSTS_REFETCH_INTERVAL_MS = 5 * 60_000;

export async function fetchHostDetail(hostId: string, signal: AbortSignal): Promise<Host> {
  const response = await authenticatedFetch(`/v1/hosts/${encodeURIComponent(hostId)}`, { signal });
  if (!response.ok) throw await apiErrorFromResponse(response);
  return response.json();
}

export function useHostFileMentions(hostId: string | null) {
  const query = useQuery({
    queryKey: ["host-file-mentions", hostId, getOmnigentServerIdentity()],
    queryFn: async ({ signal }) => {
      const deadline = AbortSignal.timeout(5_000);
      const host = await fetchHostDetail(
        hostId!,
        AbortSignal.any?.([signal, deadline]) ?? deadline,
      );
      return host.host_id === hostId && host.status === "online"
        ? (host.workspace_file_mentions ?? null)
        : null;
    },
    enabled: !!hostId,
    staleTime: 60_000,
    refetchInterval: ({ state }) =>
      state.status === "success" && Object.values(state.data ?? {}).includes(true) ? 60_000 : false,
    retry: false,
    retryOnMount: false,
    refetchOnWindowFocus: true,
    refetchOnReconnect: true,
  });
  return hostId && query.isSuccess ? query.data : null;
}

/**
 * Fetch the host list now and store it where every `useHosts` consumer reads it,
 * so a host the caller just found shows in the pickers without another poll.
 * Unfiltered; pass it through `withoutSandboxHosts` for picker semantics.
 */
export function fetchHostsNow(queryClient: QueryClient): Promise<Host[]> {
  return queryClient.fetchQuery({
    queryKey: HOSTS_QUERY_KEY,
    queryFn: () => fetchHosts(true),
    staleTime: 0,
  });
}

interface UseHostsOptions {
  enabled?: boolean;
  includeSandbox?: boolean;
  sourceHostId?: string | null;
  /** Refetch on every window refocus (paired with `staleTime: 0`) so returning
   *  to the tab is a guaranteed readiness recovery. Only the setup flow needs
   *  this; other consumers keep the 30 s stale window to avoid an app-wide bump
   *  in `/v1/hosts` volume on refocus. */
  refetchOnFocus?: boolean;
}

export function useHosts(options: UseHostsOptions = {}) {
  const streamConnected = useSessionUpdatesConnected();
  const enabled = options.enabled ?? true;
  const includeSandbox = options.includeSandbox ?? false;
  const refetchOnFocus = options.refetchOnFocus ?? false;
  const sourceHostId = options.sourceHostId;
  const select = useCallback(
    (hosts: Host[]) => withoutSandboxHosts(hosts, sourceHostId),
    [sourceHostId],
  );
  // Fallback poll cadence behind the WS hosts_changed push: an embedding host
  // can tune it via OmnigentHostConfig; otherwise healthy push uses a longer
  // safety refresh and disconnected clients keep the built-in default (60s).
  const hostsPollSeconds = getOmnigentPollIntervals()?.hosts;
  const hostsPollOverride = hostsPollSeconds !== undefined && hostsPollSeconds > 0;
  const pollMs = hostsPollOverride ? hostsPollSeconds * 1000 : 60_000;
  return useQuery({
    // Every consumer shares the one unfiltered list, so a page mixing pickers
    // and badges polls /v1/hosts once; pickers filter it in `select`.
    queryKey: HOSTS_QUERY_KEY,
    queryFn: () => fetchHosts(true),
    select: includeSandbox ? undefined : select,
    enabled,
    // Readiness is pushed live via WS (hosts_changed → invalidate in
    // SessionUpdatesProvider), so the badge normally clears within seconds of
    // `omni setup` finishing. The refocus recovery settles the case that push
    // misses: a user typically runs setup in a terminal with the tab
    // backgrounded, which pauses the interval poll AND is when a reconnect gap
    // can drop the frame. Refetching on refocus makes returning to the tab a
    // guaranteed recovery — paired with staleTime 0 so refocus always refires
    // rather than serving a stale "needs setup" from cache. Scoped to the setup
    // flow via `refetchOnFocus` so the other ~8 consumers don't pay it. The 60 s
    // interval remains the in-tab fallback.
    staleTime: refetchOnFocus ? 0 : 30_000,
    refetchOnWindowFocus: refetchOnFocus,
    refetchInterval: ({ state }) => {
      if (!enabled) return false;
      return !refetchOnFocus &&
        !hostsPollOverride &&
        reducedUiPollingEnabled() &&
        streamConnected &&
        state.status === "success" &&
        state.fetchFailureCount === 0
        ? CONNECTED_HOSTS_REFETCH_INTERVAL_MS
        : pollMs;
    },
  });
}

/** Why a host answered the model picker without a catalog. */
export type HostModelCatalogStatus = "pending" | "unavailable" | "unsupported";

/**
 * The host answered but has no catalog for the harness: its model check is
 * still running, it failed, or the harness lists none before launch. The
 * message is the picker's text for that status; `reason` keeps the cause and
 * `detail` the host's own words, e.g. how to sign the harness in.
 */
export class HostModelCatalogUnavailable extends Error {
  readonly status: HostModelCatalogStatus;
  readonly reason: string | null;
  readonly retryAfterMs: number | null;
  readonly detail: string | null;

  constructor(
    message: string,
    status: HostModelCatalogStatus,
    reason: string | null,
    retryAfterMs: number | null,
    detail: string | null = null,
  ) {
    super(message);
    this.name = "HostModelCatalogUnavailable";
    this.status = status;
    this.reason = reason;
    this.retryAfterMs = retryAfterMs;
    // Only words that add to the picker's line, e.g. "run 'cursor-agent login'".
    this.detail = detail && detail !== message ? detail : null;
  }
}

/** Re-ask after "still checking" when the host names no time. */
export const HOST_MODEL_CHECK_PENDING_RECHECK_MS = 5_000;
/** Re-ask after a failed check when the host names no backoff. */
export const HOST_MODEL_CHECK_FAILED_RECHECK_MS = 60_000;
/** The host's longest backoff after failed checks; re-asks never wait longer. */
export const HOST_MODEL_CHECK_RECHECK_MAX_MS = 600_000;
/** Re-asks are spread ±20% so pickers that heard the same answer don't return together. */
export const HOST_MODEL_CHECK_RECHECK_JITTER = 0.2;

/** What the picker says for each catalog-less answer, whatever text the host sent. */
const HOST_MODEL_CATALOG_MESSAGES: Record<HostModelCatalogStatus, string> = {
  pending: "Loading models…",
  unavailable: "Couldn't load models.",
  unsupported: "Uses the default model.",
};

/** Whether *error* says the host is still checking: show it as loading, not a failure. */
export function isHostModelCheckPending(error: unknown): boolean {
  return error instanceof HostModelCatalogUnavailable && error.status === "pending";
}

/**
 * When to ask a host again after it answered without a catalog.
 *
 * @param error - The lookup's error.
 * @param random - Jitter source, for tests.
 * @returns `false` to stop asking (the harness lists no models before launch),
 *   a jittered delay in ms, or `null` when *error* is not such an answer.
 */
export function hostModelCheckRecheckMs(
  error: unknown,
  random: () => number = Math.random,
): number | false | null {
  if (!(error instanceof HostModelCatalogUnavailable)) return null;
  if (error.status === "unsupported") return false;
  const wait =
    error.retryAfterMs ??
    (error.status === "pending"
      ? HOST_MODEL_CHECK_PENDING_RECHECK_MS
      : HOST_MODEL_CHECK_FAILED_RECHECK_MS);
  const spread =
    1 - HOST_MODEL_CHECK_RECHECK_JITTER + 2 * HOST_MODEL_CHECK_RECHECK_JITTER * random();
  return Math.min(wait * spread, HOST_MODEL_CHECK_RECHECK_MAX_MS);
}

// One jitter draw per answer. refetchInterval runs on every render and a changed
// interval restarts the timer, so a fresh draw each time would postpone the re-ask.
const recheckJitterDraws = new WeakMap<object, number>();

function recheckJitterFor(answer: unknown): () => number {
  if (typeof answer !== "object" || answer === null) return Math.random;
  return () => {
    let draw = recheckJitterDraws.get(answer);
    if (draw === undefined) {
      draw = Math.random();
      recheckJitterDraws.set(answer, draw);
    }
    return draw;
  };
}

/** Wait until the page's rate-limit window ends, including extensions made meanwhile. */
async function waitOutRateLimitWindow(signal?: AbortSignal): Promise<void> {
  const throttledMs = rateLimitWaitMs();
  if (throttledMs <= 0 || signal?.aborted) return;
  await waitUnlessAborted(throttledMs, [signal]);
  return waitOutRateLimitWindow(signal);
}

async function fetchHostModelOptions(
  hostId: string,
  harness: string,
  { refresh = false, signal }: { refresh?: boolean; signal?: AbortSignal } = {},
): Promise<NativeModelOption[]> {
  // Never ask inside the page's rate-limit window, nor once the lookup is cancelled.
  if (rateLimitWaitMs() > 0) await waitOutRateLimitWindow(signal);
  signal?.throwIfAborted();
  const res = await authenticatedFetch(
    `/v1/hosts/${encodeURIComponent(hostId)}/harnesses/${encodeURIComponent(harness)}/model-options${refresh ? "?refresh=true" : ""}`,
    // This hook re-asks after "still checking"; without the header the server waits.
    { headers: { "X-Omnigent-Accepts-Pending": "1" }, signal },
  );
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const body = (await res.json()) as { detail?: unknown };
      if (typeof body.detail === "string" && body.detail) detail = body.detail;
    } catch {
      // Non-JSON error body — keep the status-line detail.
    }
    throw new ApiError(detail, res.status, null);
  }
  const body = (await res.json()) as {
    models?: NativeModelOption[];
    error?: string;
    status?: string;
    reason?: string | null;
    retry_after_s?: number | null;
  };
  const models = body.models ?? [];
  if (body.status !== undefined && Object.hasOwn(HOST_MODEL_CATALOG_MESSAGES, body.status)) {
    const status = body.status as HostModelCatalogStatus;
    throw new HostModelCatalogUnavailable(
      HOST_MODEL_CATALOG_MESSAGES[status],
      status,
      body.reason ?? null,
      typeof body.retry_after_s === "number" ? body.retry_after_s * 1_000 : null,
      status === "unavailable" ? (body.error ?? null) : null,
    );
  }
  // Backward compatibility with servers that encoded probe failure in a 200.
  if (models.length === 0 && body.error) throw new Error(body.error);
  return models;
}

function hostModelOptionsKey(hostId: string | null, harness: string, server: string | null) {
  return ["host-model-options", hostId, harness, server] as const;
}

// Lookups whose next request asks the host to run its check again.
const forcedModelChecks = new WeakMap<QueryClient, Set<string>>();
// Each lookup's latest failure, kept while a catalog-less query refetches.
const lastModelCatalogErrors = new WeakMap<QueryClient, Map<string, Error>>();

function lastModelCatalogErrorsFor(queryClient: QueryClient): Map<string, Error> {
  let errors = lastModelCatalogErrors.get(queryClient);
  if (!errors) {
    errors = new Map();
    lastModelCatalogErrors.set(queryClient, errors);
  }
  return errors;
}

// The lookup running for each host and harness, so a retry can stop the one it replaces.
const modelLookups = new WeakMap<QueryClient, Map<string, AbortController>>();

function modelLookupsFor(queryClient: QueryClient): Map<string, AbortController> {
  let lookups = modelLookups.get(queryClient);
  if (!lookups) {
    lookups = new Map();
    modelLookups.set(queryClient, lookups);
  }
  return lookups;
}

function forcedModelChecksFor(queryClient: QueryClient): Set<string> {
  let forced = forcedModelChecks.get(queryClient);
  if (!forced) {
    forced = new Set();
    forcedModelChecks.set(queryClient, forced);
  }
  return forced;
}

/**
 * Ask the host to run a harness's failed model check again now.
 *
 * One retry request at a time per host and harness carries `refresh`; later
 * polls only observe the check it started. The host's backoff for other
 * pickers ends only if the check succeeds.
 *
 * @returns A callback that starts the retry; a no-op while its request is in flight.
 */
export function useRetryHostModelCheck(hostId: string | null, harness: string): () => void {
  const queryClient = useQueryClient();
  const server = getOmnigentServerIdentity();
  return useCallback(() => {
    if (hostId === null) return;
    const queryKey = hostModelOptionsKey(hostId, harness, server);
    const forced = forcedModelChecksFor(queryClient);
    const forcedKey = JSON.stringify(queryKey);
    if (forced.has(forcedKey)) return;
    forced.add(forcedKey);
    // A catalog-less query joins a poll in flight rather than restarting it, so
    // drop that poll first, even one still waiting out a rate limit; the retry's
    // own request then goes out right away.
    modelLookupsFor(queryClient).get(forcedKey)?.abort();
    void queryClient
      .cancelQueries({ queryKey, exact: true })
      .then(() => queryClient.refetchQueries({ queryKey, exact: true }));
  }, [queryClient, hostId, harness, server]);
}

// A shared request may start from an inactive observer while another needs retries.
const modelCatalogPollers = new WeakMap<QueryClient, Map<string, number>>();

/** Model choices available before launch, resolved on the selected host. */
export function useHostModelOptions(
  hostId: string | null,
  harness: string,
  enabled = true,
  { poll = true }: { poll?: boolean } = {},
) {
  const queryClient = useQueryClient();
  const canRefresh = enabled && hostId !== null && poll;
  const server = getOmnigentServerIdentity();
  const pollerKey = JSON.stringify([hostId, harness, server]);
  // Only committed selections participate; suspended renders leave retries alone.
  useLayoutEffect(() => {
    if (!canRefresh) return;
    let pollers = modelCatalogPollers.get(queryClient);
    if (!pollers) {
      pollers = new Map();
      modelCatalogPollers.set(queryClient, pollers);
    }
    pollers.set(pollerKey, (pollers.get(pollerKey) ?? 0) + 1);
    return () => {
      const remaining = (pollers.get(pollerKey) ?? 1) - 1;
      if (remaining > 0) pollers.set(pollerKey, remaining);
      else pollers.delete(pollerKey);
      if (pollers.size === 0) modelCatalogPollers.delete(queryClient);
    };
  }, [queryClient, pollerKey, canRefresh]);
  const queryKey = hostModelOptionsKey(hostId, harness, server);
  const forcedKey = JSON.stringify(queryKey);
  const stillListable = (query: { state: { error: unknown } }) =>
    hostModelCheckRecheckMs(query.state.error, () => 0.5) !== false;
  const query = useQuery<NativeModelOption[], Error>({
    queryKey,
    queryFn: async () => {
      const forced = forcedModelChecksFor(queryClient);
      const refresh = forced.has(forcedKey);
      const lookups = modelLookupsFor(queryClient);
      const lookup = new AbortController();
      const { signal } = lookup;
      lookups.set(forcedKey, lookup);
      let delivered = true;
      try {
        const models = await fetchHostModelOptions(hostId as string, harness, { refresh, signal });
        signal.throwIfAborted();
        lastModelCatalogErrorsFor(queryClient).delete(forcedKey);
        return models;
      } catch (error) {
        // A lookup a retry replaced leaves the shared bookkeeping to the retry.
        if (signal.aborted) {
          delivered = false;
          throw error;
        }
        if (error instanceof Error) lastModelCatalogErrorsFor(queryClient).set(forcedKey, error);
        // A 429 never reached the host, so the retry still has to ask for the check.
        delivered = !(error instanceof ApiError && error.status === 429);
        throw error;
      } finally {
        if (lookups.get(forcedKey) === lookup) lookups.delete(forcedKey);
        // One forced request per retry; the polls after it observe the check it started.
        if (refresh && delivered) forced.delete(forcedKey);
      }
    },
    enabled: enabled && hostId !== null,
    // Poll the active picker for provider changes; inactive harnesses can
    // fetch eagerly without periodic refreshes or background retries.
    staleTime: 15_000,
    // One schedule per host and harness: every observer's timer restarts on
    // each query update, so open surfaces share one request per re-ask.
    refetchInterval: (catalogQuery) => {
      const { error } = catalogQuery.state;
      // Every enabled lookup follows "still checking" to its outcome, polling or not.
      if (enabled && hostId !== null && isHostModelCheckPending(error)) {
        return hostModelCheckRecheckMs(error, recheckJitterFor(error)) as number;
      }
      if (!canRefresh) return false;
      return hostModelCheckRecheckMs(error, recheckJitterFor(error)) ?? 15_000;
    },
    ...(poll
      ? { refetchOnWindowFocus: stillListable, refetchOnReconnect: stillListable }
      : { refetchOnWindowFocus: false, refetchOnReconnect: false }),
    // Retry boot-probe races; catalog failures and 504s wait for the next poll.
    retry: (failureCount, error) =>
      !(error instanceof HostModelCatalogUnavailable) &&
      !(error instanceof ApiError && error.status === 504) &&
      (modelCatalogPollers.get(queryClient)?.get(pollerKey) ?? 0) > 0 &&
      failureCount < 6,
    retryDelay: (attempt) => Math.min(5_000, 1_000 * 2 ** attempt),
  });
  const previouslyRefreshing = useRef(canRefresh);
  const { isError, isFetching, refetch } = query;
  useEffect(() => {
    const becameSelected = canRefresh && !previouslyRefreshing.current;
    previouslyRefreshing.current = canRefresh;
    // Retry failed prefetches on selection without restarting exhausted retries.
    if (becameSelected && isError && !isFetching) void refetch();
  }, [canRefresh, isError, isFetching, refetch]);
  // React Query drops a catalog-less query's error while it refetches; keep the
  // last one so an open menu keeps its reason instead of flashing "Loading".
  const retained =
    query.isPending && query.isFetching && query.errorUpdateCount > 0
      ? lastModelCatalogErrorsFor(queryClient).get(forcedKey)
      : undefined;
  if (retained === undefined) return query;
  return {
    ...query,
    error: retained,
    isError: true,
    isPending: false,
    isLoading: false,
    status: "error",
  } as UseQueryResult<NativeModelOption[], Error>;
}

export interface InstallHarnessResult {
  object: "harness_install";
  harness: string;
  configured_harnesses: Record<string, boolean | string>;
  version: string | null;
  gateway_inference: Record<string, boolean> | null;
  harness_accounts?: Record<string, HarnessAccount> | null;
}

async function responseDetail(res: Response): Promise<string> {
  let detail = `${res.status} ${res.statusText}`;
  try {
    const body = (await res.json()) as { detail?: unknown };
    if (typeof body.detail === "string" && body.detail) detail = body.detail;
  } catch {
    // Non-JSON error body — keep the status-line detail.
  }
  return detail;
}

export interface RefreshHarnessesResult {
  configured_harnesses: Record<string, boolean | string>;
  gateway_inference: Record<string, boolean> | null;
  harness_accounts?: Record<string, HarnessAccount> | null;
}

export interface RefreshHarnessAccountsResult {
  harness_accounts: Record<string, HarnessAccount> | null;
}

/** Request one throttled account probe; old servers silently opt out. */
export async function refreshHarnessAccountsOnHost(
  hostId: string,
): Promise<RefreshHarnessAccountsResult | null> {
  const res = await authenticatedFetch(
    `/v1/hosts/${encodeURIComponent(hostId)}/harnesses/accounts/refresh`,
    { method: "POST" },
  );
  if (res.status === 404 || res.status === 405) return null;
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as RefreshHarnessAccountsResult;
}

/** Probe accounts once when Settings selects a capable host; never poll. */
export function useRefreshHarnessAccounts(hostId: string | null, enabled: boolean) {
  const queryClient = useQueryClient();
  const query = useQuery({
    queryKey: ["harness-accounts-refresh", hostId],
    queryFn: () => refreshHarnessAccountsOnHost(hostId as string),
    enabled: enabled && hostId !== null,
    staleTime: 0,
    refetchOnWindowFocus: false,
    refetchInterval: false,
    retry: false,
  });
  useEffect(() => {
    if (hostId === null || query.data === undefined || query.data === null) return;
    queryClient.setQueriesData<Host[]>({ queryKey: ["hosts"] }, (hosts) =>
      hosts?.map((host) =>
        host.host_id === hostId
          ? { ...host, harness_accounts: query.data?.harness_accounts ?? null }
          : host,
      ),
    );
  }, [hostId, query.data, queryClient]);
  return query;
}

/** Force the selected host to refresh harness readiness. */
export async function refreshHarnessesOnHost(hostId: string): Promise<RefreshHarnessesResult> {
  const res = await authenticatedFetch(
    `/v1/hosts/${encodeURIComponent(hostId)}/harnesses/refresh`,
    { method: "POST" },
  );
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as RefreshHarnessesResult;
}

export async function installHarnessOnHost(
  hostId: string,
  harness: string,
): Promise<InstallHarnessResult> {
  const res = await authenticatedFetch(
    `/v1/hosts/${encodeURIComponent(hostId)}/harnesses/${encodeURIComponent(harness)}/install`,
    { method: "POST" },
  );
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as InstallHarnessResult;
}

/**
 * Install a missing harness onto a connected host from the UI.
 *
 * POSTs to the flag-gated install endpoint; the server drives the same
 * installer `omni setup` uses and returns the host's refreshed readiness.
 * On success we write that map straight into every cached host list so the
 * "needs setup" badge flips to ready without waiting for the 60 s poll or a
 * reconnect. The caller passes the harness id (e.g. `"codex"`); only ids in the
 * server's `installable_harnesses` set should be offered (see
 * `harnessInstallableOnHost`).
 *
 * Concurrent installs of different harnesses are supported: each `mutate()`
 * call runs independently, and callers track per-harness in-flight state via
 * the call's own `onSettled` (see `HarnessSetupDialog`) rather than the shared
 * observer's `isPending`, which only reflects the latest call.
 */
/** Stable mutation key for harness-install mutations on a host. Lets the setup
 *  dialog read per-harness in-flight state via {@link useInstallingHarnesses}
 *  regardless of which install fired last (a shared observer only remembers the
 *  latest call's callbacks — see the comment in {@link useInstallHarness}). */
export function installHarnessMutationKey(hostId: string): readonly unknown[] {
  return ["install-harness", hostId];
}

export function useInstallHarness(hostId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationKey: installHarnessMutationKey(hostId),
    mutationFn: (harness: string) => installHarnessOnHost(hostId, harness),
    onSuccess: (result) => {
      // Patch the refreshed readiness into every ["hosts", …] cache entry
      // (filtered + unfiltered) so the badge updates immediately. This lives at
      // config level (not the per-call mutate() options) on purpose: config
      // callbacks fire per-mutation from the Mutation object, so a concurrent
      // second install can't orphan the first one's cache patch — unlike the
      // observer's per-call callbacks, which the later mutate() overwrites.
      queryClient.setQueriesData<Host[]>({ queryKey: ["hosts"] }, (hosts) =>
        hosts?.map((h) =>
          h.host_id === hostId
            ? {
                ...h,
                configured_harnesses: result.configured_harnesses,
                gateway_inference: result.gateway_inference,
                ...(result.harness_accounts !== undefined
                  ? { harness_accounts: result.harness_accounts }
                  : {}),
              }
            : h,
        ),
      );
    },
  });
}

/**
 * The set of harness ids with an install currently in flight on *hostId*.
 *
 * Reads React Query's global mutation state (filtered to this host's install
 * mutations), so it reflects EVERY pending install regardless of which one
 * fired last. The setup dialog is a single persistent instance sharing one
 * install mutation observer; that observer only remembers the latest call's
 * per-call callbacks, so tracking in-flight installs via a local set fed by
 * mutate()'s onSettled loses any earlier install when a second one starts —
 * leaving the first harness stuck showing "Installing…" forever. Deriving the
 * set from mutation state instead is observer-independent and self-heals.
 */
export function useInstallingHarnesses(hostId: string): ReadonlySet<string> {
  const pending = useMutationState({
    filters: { mutationKey: installHarnessMutationKey(hostId), status: "pending" },
    select: (mutation) => mutation.state.variables as string | undefined,
  });
  return new Set(pending.filter((h): h is string => typeof h === "string"));
}

/** Payload for {@link useStoreCredential}: an API key, a gateway, or adopt. */
export interface StoreCredentialInput {
  harness: string;
  kind: "key" | "gateway" | "adopt";
  /** The API key / gateway token for `key` / `gateway`; omitted for `adopt`. */
  secret?: string;
  /** Gateway base URL (required for `kind: "gateway"`). */
  base_url?: string;
  /** Family default model id to pin. Accepted by the backend but not yet
   *  surfaced by the v1 form — reserved for a follow-up. */
  default_model?: string;
  /** OpenAI wire protocol (`"chat"` / `"responses"`), gateway/key openai only.
   *  Reserved for a follow-up like {@link default_model}. */
  wire_api?: string;
  /** For `kind: "adopt"`, the host env var to reference. */
  env_var?: string;
}

export interface StoreCredentialResult {
  object: "harness_credential";
  harness: string;
  configured_harnesses: Record<string, boolean | string>;
  harness_accounts?: Record<string, HarnessAccount> | null;
}

/**
 * Write a harness provider credential onto a connected host from the UI.
 *
 * POSTs to the flag-gated credential endpoint; the server forwards the secret
 * to the host daemon, which writes it (keychain + a `providers:` reference) and
 * returns the host's refreshed readiness. On success we patch that map into
 * every cached host list so the harness badge flips (yellow → green) without a
 * reconnect. The secret rides in the request body and is never held server-side.
 */
export function useStoreCredential(hostId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async (input: StoreCredentialInput): Promise<StoreCredentialResult> => {
      const { harness, ...body } = input;
      const res = await authenticatedFetch(
        `/v1/hosts/${encodeURIComponent(hostId)}/harnesses/${encodeURIComponent(harness)}/credential`,
        {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify(body),
        },
      );
      if (!res.ok) throw new Error(await responseDetail(res));
      return (await res.json()) as StoreCredentialResult;
    },
    // This mutation-level onSuccess patches the ["hosts"] cache (badge flip) and
    // invalidates the detect query so a just-adopted credential stops showing.
    // Callers may ALSO pass a call-level onSuccess (toast + close the form);
    // react-query fires both — don't consolidate them, or the cache patch here
    // is lost.
    onSuccess: (result) => {
      queryClient.setQueriesData<Host[]>({ queryKey: ["hosts"] }, (hosts) =>
        hosts?.map((h) =>
          h.host_id === hostId
            ? {
                ...h,
                configured_harnesses: result.configured_harnesses,
                ...(result.harness_accounts !== undefined
                  ? { harness_accounts: result.harness_accounts }
                  : {}),
              }
            : h,
        ),
      );
      // A written/adopted credential changes what's adoptable — refetch it.
      void queryClient.invalidateQueries({ queryKey: ["detected-credentials", hostId] });
    },
  });
}

export interface HarnessLoginStart {
  login_id: string;
  verification_url: string;
  user_code: string;
  /** Unix epoch seconds. */
  expires_at: number;
}

export type HarnessLoginStartResult =
  ({ kind: "started" } & HarnessLoginStart) | { kind: "busy"; login_id: string };

export interface HarnessLoginStatus {
  status: "pending" | "succeeded" | "failed" | "cancelled" | "expired";
  error?: string | null;
  expired: boolean;
  configured_harnesses?: Record<string, boolean | string>;
  harness_accounts?: Record<string, HarnessAccount> | null;
}

export interface HarnessLogoutResult {
  configured_harnesses: Record<string, boolean | string> | null;
  harness_accounts: Record<string, HarnessAccount> | null;
}

function harnessAccountUrl(
  hostId: string,
  harness: string,
  operation: "login" | "logout",
  loginId?: string,
): string {
  const accountKey = harnessAccountKey(harness);
  const base = `/v1/hosts/${encodeURIComponent(hostId)}/harnesses/${encodeURIComponent(accountKey)}/${operation}`;
  return loginId === undefined ? base : `${base}/${encodeURIComponent(loginId)}`;
}

interface HarnessLoginErrorBody {
  code?: string;
  login_id?: string;
  message?: string;
  detail?: string;
  error?: { code?: string; login_id?: string; message?: string };
}

export async function startHarnessLogin(
  hostId: string,
  harness: string,
): Promise<HarnessLoginStartResult> {
  const res = await authenticatedFetch(harnessAccountUrl(hostId, harness, "login"), {
    method: "POST",
  });
  if (!res.ok) {
    const errorResponse = res.clone();
    let body: HarnessLoginErrorBody = {};
    try {
      body = (await res.json()) as HarnessLoginErrorBody;
    } catch {
      // Keep the status-line fallback for empty/non-JSON responses.
    }
    const code = body.error?.code ?? body.code ?? null;
    const loginId = body.error?.login_id ?? body.login_id;
    if (res.status === 409 && code === "login_busy" && loginId) {
      return { kind: "busy", login_id: loginId };
    }
    throw await apiErrorFromResponse(errorResponse);
  }
  const login = (await res.json()) as HarnessLoginStart;
  if (!isSecureVerificationUrl(login.verification_url)) {
    throw new Error("The host returned an invalid sign-in link.");
  }
  return { kind: "started", ...login };
}

export function isSecureVerificationUrl(value: string): boolean {
  try {
    return new URL(value).protocol === "https:";
  } catch {
    return false;
  }
}

export async function fetchHarnessLogin(
  hostId: string,
  harness: string,
  loginId: string,
  signal?: AbortSignal,
): Promise<HarnessLoginStatus> {
  const res = await authenticatedFetch(harnessAccountUrl(hostId, harness, "login", loginId), {
    signal,
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as HarnessLoginStatus;
}

export async function cancelHarnessLogin(
  hostId: string,
  harness: string,
  loginId: string,
): Promise<void> {
  const res = await authenticatedFetch(harnessAccountUrl(hostId, harness, "login", loginId), {
    method: "DELETE",
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
}

export async function logoutHarnessOnHost(
  hostId: string,
  harness: string,
): Promise<HarnessLogoutResult> {
  const res = await authenticatedFetch(harnessAccountUrl(hostId, harness, "logout"), {
    method: "POST",
  });
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as HarnessLogoutResult;
}

/** A credential already on the host, offered for one-click adopt (non-secret). */
export interface DetectedCredential {
  family: string;
  source: string;
  env_var: string | null;
}

/**
 * Fetch the credentials already present on a host, for the adopt affordance.
 *
 * Hits the flag-gated detect endpoint; the server asks the host daemon for
 * NON-secret descriptors (family + source label + env var name) of adoptable
 * credentials. Enabled only when a host id is given and `enabled` is set (the
 * dialog turns it on only for a harness whose credential the UI can write), so
 * we don't probe hosts for closed dialogs.
 */
export function useDetectedCredentials(hostId: string | null | undefined, enabled: boolean) {
  return useQuery({
    queryKey: ["detected-credentials", hostId],
    queryFn: async (): Promise<DetectedCredential[]> => {
      const res = await authenticatedFetch(
        `/v1/hosts/${encodeURIComponent(hostId ?? "")}/credentials/detected`,
      );
      if (!res.ok) throw new Error(`${res.status} ${res.statusText}`);
      const body = (await res.json()) as { credentials?: DetectedCredential[] };
      return Array.isArray(body.credentials) ? body.credentials : [];
    },
    enabled: enabled && !!hostId,
    staleTime: 30_000,
  });
}

export interface HarnessStartup {
  command: string;
  resolved_path: string | null;
  command_source: "env" | "config" | "default";
  arg_count: number;
  /** Null when an older host reports only the count. */
  args?: string[] | null;
  configured_command?: string | null;
  configured_args?: string[] | null;
  environment?: {
    inherit: boolean;
    variables: Record<string, string>;
    unset: string[];
  } | null;
}

export function useHarnessStartup(hostId: string, harness: string) {
  return useQuery({
    queryKey: ["harness-startup", hostId, harness],
    queryFn: async (): Promise<HarnessStartup> => {
      const res = await authenticatedFetch(
        `/v1/hosts/${encodeURIComponent(hostId)}/harnesses/${encodeURIComponent(harness)}/startup`,
      );
      if (!res.ok) throw new ApiError("Couldn't load launch settings", res.status, null);
      return (await res.json()) as HarnessStartup;
    },
    retry: false,
    staleTime: 30_000,
  });
}

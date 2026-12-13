import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import { authenticatedFetch } from "@/lib/identity";
import { useViewerId } from "./useViewerId";

/** ``GET /v1/main-session``: the caller's Main session. */
export interface MainSessionState {
  /** The caller's Main session, or null when they have none yet. */
  session_id: string | null;
}

/** A request the server refused, with its HTTP status. */
export class MainSessionError extends Error {
  readonly status: number;

  constructor(message: string, status: number) {
    super(message);
    this.status = status;
  }
}

/** Whether *error* says the server that answered doesn't offer Main, such as an older replica. */
export function isMainSessionUnsupported(error: unknown): boolean {
  return error instanceof MainSessionError && error.status === 404;
}

async function readJson(res: Response): Promise<MainSessionState> {
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new MainSessionError(
      body?.error?.message ?? `${res.status} ${res.statusText}`,
      res.status,
    );
  }
  return (await res.json()) as MainSessionState;
}

const MAIN_SESSION_QUERY_KEY = "main-session";

function useMainSessionKey() {
  const viewerId = useViewerId();
  return [
    MAIN_SESSION_QUERY_KEY,
    getOmnigentServerIdentity() ?? `mount:${getOmnigentHostGeneration()}`,
    viewerId,
  ];
}

// A 404 is an answer: this server doesn't offer Main.
const retryUnlessUnsupported = (failures: number, error: Error) =>
  !isMainSessionUnsupported(error) && failures < 3;

/**
 * The caller's Main session where the server offers it; ``state`` is undefined while loading,
 * where it is not offered, or where the server that answered doesn't know it (404), so callers
 * treat all three as off.
 */
export function useMainSession() {
  const info = useServerInfo();
  const advertised = isFeatureEnabled(info, "main_session");
  const queryKey = useMainSessionKey();
  const query = useQuery({
    queryKey,
    enabled: advertised,
    staleTime: 60_000,
    retry: retryUnlessUnsupported,
    queryFn: async () => readJson(await authenticatedFetch("/v1/main-session")),
  });
  return mainSessionResult(advertised, query);
}

/**
 * The caller's Main session as read for one visit, by ``visit`` (the navigation's key). Each
 * visit starts its own request, never sharing one that began before it, such as the sidebar's,
 * and copies the answer into the shared cache.
 */
export function useMainSessionVisit(visit: string) {
  const info = useServerInfo();
  const advertised = isFeatureEnabled(info, "main_session");
  const queryClient = useQueryClient();
  const sharedKey = useMainSessionKey();
  const query = useQuery({
    queryKey: [...sharedKey, "visit", visit],
    enabled: advertised,
    staleTime: 0,
    gcTime: 0,
    retry: retryUnlessUnsupported,
    queryFn: async ({ signal }) => {
      const startedAt = Date.now();
      let state: MainSessionState;
      try {
        state = await readJson(await authenticatedFetch("/v1/main-session", { signal }));
      } catch (error) {
        // An older server answered: the logo reads again, and follows what the next one says.
        if (isMainSessionUnsupported(error)) {
          void queryClient.invalidateQueries({ queryKey: sharedKey, exact: true });
        }
        throw error;
      }
      // A cancelled read, or one a newer write overtook (a Main just chosen), mustn't replace it.
      const shared = queryClient.getQueryState(sharedKey);
      if (!signal.aborted && (shared === undefined || shared.dataUpdatedAt <= startedAt)) {
        // An older shared read still in flight, such as the sidebar's, would land after this
        // one and replace it, so it's cancelled first.
        await queryClient.cancelQueries({ queryKey: sharedKey, exact: true });
        if (!signal.aborted) queryClient.setQueryData(sharedKey, state);
      }
      return state;
    },
  });
  return mainSessionResult(advertised, query);
}

function mainSessionResult(
  advertised: boolean,
  query: ReturnType<typeof useQuery<MainSessionState>>,
) {
  const available = advertised && !isMainSessionUnsupported(query.error);
  // Cached data a failed read left behind may name a session since archived elsewhere.
  const state = available && !query.isError ? query.data : undefined;
  return { available, state, query };
}

/** Makes a session the caller's Main session; refused (409) while another is open. */
export function useChooseMainSession() {
  const queryClient = useQueryClient();
  const queryKey = useMainSessionKey();
  return useMutation({
    mutationFn: async (sessionId: string) =>
      readJson(
        await authenticatedFetch("/v1/main-session", {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ session_id: sessionId }),
        }),
      ),
    // A read in flight when the change is sent may carry the old value; drop it.
    onMutate: () => queryClient.cancelQueries({ queryKey }),
    onSuccess: async (data) => {
      await queryClient.cancelQueries({ queryKey });
      queryClient.setQueryData(queryKey, data);
    },
    // A refusal (another tab made one first) means the cached value is stale.
    onError: () => queryClient.invalidateQueries({ queryKey }),
  });
}

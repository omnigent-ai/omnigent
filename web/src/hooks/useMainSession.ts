import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import { ApiError, apiErrorFromResponse } from "@/lib/apiError";
import { authenticatedFetch } from "@/lib/identity";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { useViewerId } from "./useViewerId";

/** ``GET /v1/main-session``: the caller's Main session. */
export interface MainSessionState {
  /** The caller's Main session, or null when they have none yet. */
  session_id: string | null;
}

/** Whether *error* says the server that answered doesn't offer Main, such as an older replica. */
export function isMainSessionUnsupported(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404;
}

async function readJson(res: Response): Promise<MainSessionState> {
  if (!res.ok) throw await apiErrorFromResponse(res);
  return (await res.json()) as MainSessionState;
}

const MAIN_SESSION_QUERY_KEY = "main-session";

// How many times each viewer's Main session was chosen here, by its shared query key. A read
// that was on its way when a choice landed answers from before it, so it doesn't publish.
const choiceCounts = new Map<string, number>();

function choicesMade(sharedKey: readonly unknown[]): number {
  return choiceCounts.get(JSON.stringify(sharedKey)) ?? 0;
}

function recordChoice(sharedKey: readonly unknown[]): void {
  const key = JSON.stringify(sharedKey);
  choiceCounts.set(key, (choiceCounts.get(key) ?? 0) + 1);
}

function useMainSessionKey() {
  const viewerId = useViewerId();
  return [
    MAIN_SESSION_QUERY_KEY,
    getOmnigentServerIdentity() ?? `mount:${getOmnigentHostGeneration()}`,
    viewerId,
  ];
}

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
    // A 4xx such as 404 (this server doesn't offer Main) is an answer, not a failure to retry.
    retry: (failures, error) => isRetryableRequestError(error) && failures < 3,
    queryFn: async () => readJson(await authenticatedFetch("/v1/main-session")),
  });
  return mainSessionResult(advertised, query);
}

/**
 * Whether *sessionId* is the caller's Main session. Main takes a message the moment it's sent,
 * whatever the device's Always steer preference; false where Main isn't offered or not loaded.
 */
export function useIsMainSession(sessionId: string | null | undefined): boolean {
  const { state } = useMainSession();
  return sessionId != null && state?.session_id === sessionId;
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
    // A 4xx such as 404 (this server doesn't offer Main) is an answer, not a failure to retry.
    retry: (failures, error) => isRetryableRequestError(error) && failures < 3,
    queryFn: async ({ signal }) => {
      // A shared read already on its way began before this visit; it mustn't land after it.
      await queryClient.cancelQueries({ queryKey: sharedKey, exact: true });
      const choices = choicesMade(sharedKey);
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
      // A cancelled read, or one a Main chosen while it was on its way overtook, mustn't
      // replace the shared state.
      if (!signal.aborted && choicesMade(sharedKey) === choices) {
        queryClient.setQueryData(sharedKey, state);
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
          retryRateLimited: true,
          replaces: "settings:main-session",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ session_id: sessionId }),
        }),
      ),
    // A read in flight when the change is sent may carry the old value; drop it.
    onMutate: () => queryClient.cancelQueries({ queryKey }),
    onSuccess: async (data) => {
      await queryClient.cancelQueries({ queryKey });
      recordChoice(queryKey);
      queryClient.setQueryData(queryKey, data);
    },
    // A refusal (another tab made one first) means the cached value is stale.
    onError: () => queryClient.invalidateQueries({ queryKey }),
  });
}

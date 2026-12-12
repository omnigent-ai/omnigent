import { type QueryClient, useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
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

/**
 * Reads the Main session again after sessions were archived, restored or deleted. A cached Main
 * among `retired` (archived or deleted) is dropped at once, so nothing opens it while the read
 * is in flight or if it fails.
 */
export function refreshMainSession(queryClient: QueryClient, retired: readonly string[]): void {
  if (retired.length > 0) {
    queryClient.setQueriesData<MainSessionState>({ queryKey: [MAIN_SESSION_QUERY_KEY] }, (old) =>
      old?.session_id != null && retired.includes(old.session_id) ? { session_id: null } : old,
    );
  }
  void queryClient.invalidateQueries({ queryKey: [MAIN_SESSION_QUERY_KEY] });
}

/**
 * The caller's Main session where the server offers it; ``state`` is undefined while loading,
 * where it is not offered, or where the server that answered doesn't know it (404), so callers
 * treat all three as off. ``fresh`` reads it again on mount rather than trust the cache.
 */
export function useMainSession({ fresh = false }: { fresh?: boolean } = {}) {
  const info = useServerInfo();
  const advertised = isFeatureEnabled(info, "main_session");
  const queryKey = useMainSessionKey();
  const query = useQuery({
    queryKey,
    enabled: advertised,
    staleTime: 60_000,
    refetchOnMount: fresh ? "always" : true,
    // A 404 is an answer: this server doesn't offer Main.
    retry: (failures, error) => !isMainSessionUnsupported(error) && failures < 3,
    queryFn: async () => readJson(await authenticatedFetch("/v1/main-session")),
  });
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

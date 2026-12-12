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

function useMainSessionKey() {
  const viewerId = useViewerId();
  return [
    "main-session",
    getOmnigentServerIdentity() ?? `mount:${getOmnigentHostGeneration()}`,
    viewerId,
  ];
}

/**
 * The caller's Main session where the server offers it; ``state`` is undefined while loading
 * or where it is not offered, so callers treat both as off.
 */
export function useMainSession() {
  const info = useServerInfo();
  const available = isFeatureEnabled(info, "main_session");
  const queryKey = useMainSessionKey();
  const query = useQuery({
    queryKey,
    enabled: available,
    staleTime: 60_000,
    queryFn: async () => readJson(await authenticatedFetch("/v1/main-session")),
  });
  return { available, state: available ? query.data : undefined, query };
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

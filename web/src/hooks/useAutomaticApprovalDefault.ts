import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import { authenticatedFetch } from "@/lib/identity";
import { useViewerId } from "./useViewerId";

const ROUTE = "/v1/settings/automatic-approval";

/** ``GET /v1/settings/automatic-approval``. */
export interface AutomaticApprovalDefault {
  /** Whether the caller's new sessions start in their harness's automatic-review mode. */
  enabled: boolean;
}

async function readJson(res: Response): Promise<AutomaticApprovalDefault> {
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new Error(body?.error?.message ?? `${res.status} ${res.statusText}`);
  }
  return (await res.json()) as AutomaticApprovalDefault;
}

function settingKey(viewerId: string | null) {
  return [
    "automatic-approval-default",
    getOmnigentServerIdentity() ?? `mount:${getOmnigentHostGeneration()}`,
    viewerId,
  ];
}

/**
 * The caller's automatic approval default. ``enabled`` is false while loading,
 * on error, and on servers without the setting; ``loaded`` says whether it is known.
 */
export function useAutomaticApprovalDefault() {
  return useAutomaticApprovalDefaultFor(useViewerId());
}

/** {@link useAutomaticApprovalDefault} for a caller that already tracks the viewer id. */
export function useAutomaticApprovalDefaultFor(viewerId: string | null) {
  const info = useServerInfo();
  const available = info !== "loading" && info.automatic_approval_default === true;
  const queryKey = settingKey(viewerId);
  const query = useQuery({
    queryKey,
    // The setting is per user, so wait for the viewer rather than cache it unowned.
    enabled: available && viewerId !== null,
    staleTime: 60_000,
    queryFn: async () => readJson(await authenticatedFetch(ROUTE)),
  });
  return {
    available,
    loaded: available && query.data !== undefined,
    enabled: available && query.data?.enabled === true,
    query,
  };
}

/** Turn the caller's automatic approval default on or off. */
export function useSetAutomaticApprovalDefault() {
  const queryClient = useQueryClient();
  const queryKey = settingKey(useViewerId());
  return useMutation({
    mutationFn: async (enabled: boolean) =>
      readJson(
        await authenticatedFetch(ROUTE, {
          method: "PUT",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ enabled }),
        }),
      ),
    // A GET in flight when the switch flips may carry the old value; drop it so
    // the accepted setting is what the cache keeps. The key is the save's viewer.
    onMutate: async () => {
      await queryClient.cancelQueries({ queryKey });
      return { savedKey: queryKey };
    },
    onSuccess: async (data, _enabled, context) => {
      await queryClient.cancelQueries({ queryKey: context.savedKey });
      queryClient.setQueryData(context.savedKey, data);
    },
    // The PUT may have committed even though its response failed.
    onError: (_error, _enabled, context) =>
      queryClient.invalidateQueries({ queryKey: context?.savedKey ?? queryKey }),
  });
}

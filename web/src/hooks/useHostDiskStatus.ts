import { useQuery } from "@tanstack/react-query";
import { authenticatedFetch } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";
import type { Host } from "./useHosts";

export function useHostDiskStatus(hostId: string | null | undefined, supported: boolean) {
  return useQuery({
    queryKey: ["hosts", { diskStatusHostId: hostId }],
    // Older servers omit disk_status from their host list and have no report to read.
    enabled: supported && Boolean(hostId),
    queryFn: async ({ signal }) => {
      const response = await authenticatedFetch(`/v1/hosts/${encodeURIComponent(hostId!)}`, {
        signal,
      });
      if (!response.ok) throw await apiErrorFromResponse(response);
      // Shared host-readiness updates expect arrays in every hosts cache entry.
      return [(await response.json()) as Host];
    },
    select: (hosts: Host[]) =>
      hosts[0]?.status === "online" ? (hosts[0].disk_status ?? null) : null,
    staleTime: 0,
    refetchOnWindowFocus: true,
    refetchInterval: hostId ? 60_000 : false,
  });
}

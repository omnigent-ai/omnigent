import { useQuery } from "@tanstack/react-query";
import { useEffect, useReducer } from "react";
import { authenticatedFetch } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";
import type { Host } from "./useHosts";

const REPORT_LIFETIME_MS = 10 * 60_000;

export function useHostDiskStatus(
  hostId: string | null | undefined,
  listedHost: Host | null | undefined,
) {
  const supported = listedHost?.disk_status !== undefined;
  const [, expire] = useReducer((revision: number) => revision + 1, 0);
  const query = useQuery({
    queryKey: ["hosts", { diskStatusHostId: hostId }],
    // Older servers omit disk_status from their host list and have no report to read.
    enabled: supported && Boolean(hostId),
    queryFn: async ({ signal }) => {
      const response = await authenticatedFetch(`/v1/hosts/${encodeURIComponent(hostId!)}`, {
        signal,
      });
      if (!response.ok) throw await apiErrorFromResponse(response);
      // Shared host-readiness updates expect arrays in every hosts cache entry.
      const host = (await response.json()) as Host;
      return [{ ...host, diskStatusReceivedAt: Date.now() }];
    },
    staleTime: 0,
    refetchOnWindowFocus: true,
    refetchInterval: hostId ? 60_000 : false,
  });
  const now = Date.now();
  const detail = query.data?.[0];
  const detailFresh =
    detail?.diskStatusReceivedAt !== undefined &&
    now < detail.diskStatusReceivedAt + REPORT_LIFETIME_MS;
  const selectedHost = !query.isError && detailFresh ? detail : listedHost;
  // Bound whichever source supplies the display using its browser receipt time.
  const expiresAt =
    selectedHost?.diskStatusReceivedAt === undefined
      ? 0
      : selectedHost.diskStatusReceivedAt + REPORT_LIFETIME_MS;
  const fresh = supported && now < expiresAt;
  useEffect(() => {
    if (!fresh) return;
    // A stalled refresh may never settle, so polling cannot own display expiry.
    const timer = setTimeout(expire, Math.max(0, expiresAt - Date.now()));
    return () => clearTimeout(timer);
  }, [expiresAt, fresh]);

  const data =
    fresh && selectedHost?.status === "online" ? (selectedHost.disk_status ?? null) : null;
  return { ...query, data };
}

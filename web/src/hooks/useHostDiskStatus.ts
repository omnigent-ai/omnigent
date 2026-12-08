import { useQuery } from "@tanstack/react-query";
import { useEffect, useReducer } from "react";
import { authenticatedFetch } from "@/lib/identity";
import { apiErrorFromResponse } from "@/lib/sessionsApi";
import type { Host } from "./useHosts";

const REPORT_LIFETIME_MS = 10 * 60_000;

export function useHostDiskStatus(hostId: string | null | undefined, supported: boolean) {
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
  // Use client receipt time so server clock skew cannot prolong a cached warning.
  const expiresAt = (query.data?.[0]?.diskStatusReceivedAt ?? 0) + REPORT_LIFETIME_MS;
  useEffect(() => {
    const remaining = expiresAt - Date.now();
    if (!supported || remaining <= 0) return;
    // A stalled refresh may never settle, so polling cannot own display expiry.
    const timer = setTimeout(expire, remaining);
    return () => clearTimeout(timer);
  }, [expiresAt, supported]);

  const host = query.data?.[0];
  const data = !supported
    ? null
    : query.isError || Date.now() >= expiresAt
      ? undefined
      : host?.status === "online"
        ? (host.disk_status ?? null)
        : null;
  // Undefined asks consumers to use the list; null is a known empty detail report.
  return { ...query, data };
}

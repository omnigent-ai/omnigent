import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { fetchHarnessReport, updateHarnessOnHost } from "@/lib/harnessReport";

/** Query key prefix for one host's harness version report. */
export function harnessReportQueryKey(hostId: string): readonly unknown[] {
  return ["harness-report", hostId];
}

/**
 * The host's harness version report. Fetched on demand only: `enabled` is false
 * while the `harness_install` feature is off, so no request is sent then. Latest
 * versions are requested only when `checkLatest` is set.
 */
export function useHarnessReport(hostId: string | null, enabled: boolean, checkLatest: boolean) {
  return useQuery({
    queryKey: [...harnessReportQueryKey(hostId ?? ""), checkLatest],
    queryFn: () => fetchHarnessReport(hostId as string, checkLatest),
    enabled: enabled && hostId !== null,
    staleTime: 60_000,
    refetchOnWindowFocus: false,
  });
}

/** Update one harness on a host, then refresh that host's report. */
export function useUpdateHarness(hostId: string) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ harness, force }: { harness: string; force: boolean }) =>
      updateHarnessOnHost(hostId, harness, force),
    onSuccess: (outcome) => {
      if (outcome.kind === "updated") {
        void queryClient.invalidateQueries({ queryKey: harnessReportQueryKey(hostId) });
      }
    },
  });
}

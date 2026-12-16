import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import {
  fetchHarnessReport,
  reportIdForHarness,
  updateHarnessOnHost,
  type HarnessReportRow,
  type HarnessVersionView,
} from "@/lib/harnessReport";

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

/** The settings list's view of one host's harness versions. */
export interface HarnessVersions {
  /** False while the `harness_install` feature is off or no host is selected. */
  enabled: boolean;
  /** True when the host predates the report, so the feature is hidden for it. */
  hidden: boolean;
  /** True while a latest-version check is in flight. */
  checking: boolean;
  /** Epoch milliseconds of the last completed check, or null before one ran. */
  checkedAt: number | null;
  /** Plain-words error from the last load or check, or null. */
  checkFailure: string | null;
  /** Runs the latest-version check, or re-runs it when one already ran. */
  checkForUpdates: () => void;
  /** The version line for a settings harness slug; null when the host does not report it. */
  forHarness: (harness: string) => HarnessVersionView | null;
}

/**
 * Harness versions for the selected host. Installed versions load when the section
 * opens; latest versions load only after "Check for updates". An update refreshes
 * the report, and its refusal or failure is kept per harness.
 */
export function useHarnessVersions(hostId: string | null, enabled: boolean): HarnessVersions {
  const [checkLatest, setCheckLatest] = useState(false);
  const report = useHarnessReport(hostId, enabled, checkLatest);
  const update = useUpdateHarness(hostId ?? "");
  const [busy, setBusy] = useState<{ harness: string; runningSessions: number | null } | null>(
    null,
  );
  const [failure, setFailure] = useState<{ harness: string; message: string } | null>(null);

  const rows: HarnessReportRow[] = report.data?.harnesses ?? [];
  const hidden = report.isSuccess && report.data === null;
  const failedLookups = rows.filter((row) => row.latest_error !== null).length;

  const attemptUpdate = (harness: string, force: boolean) => {
    setFailure(null);
    update.mutate(
      { harness, force },
      {
        onSuccess: (outcome) =>
          setBusy(
            outcome.kind === "busy" ? { harness, runningSessions: outcome.runningSessions } : null,
          ),
        onError: (error) => setFailure({ harness, message: error.message }),
      },
    );
  };

  const forHarness = (harness: string): HarnessVersionView | null => {
    const id = reportIdForHarness(harness);
    const row = rows.find((candidate) => candidate.harness === id);
    if (row === undefined) return null;
    return {
      row,
      updating: update.isPending && update.variables?.harness === id,
      busy: busy?.harness === id ? { runningSessions: busy.runningSessions } : null,
      failure: failure?.harness === id ? failure.message : null,
      onUpdate: () => attemptUpdate(id, false),
      onUpdateAnyway: () => attemptUpdate(id, true),
    };
  };

  let checkFailure: string | null = null;
  if (report.isError) {
    checkFailure = checkLatest
      ? "Couldn't check for updates. Try again."
      : "Couldn't load harness versions. Try again.";
  } else if (checkLatest && failedLookups > 0) {
    checkFailure = `Couldn't reach the package registry for ${failedLookups} ${
      failedLookups === 1 ? "harness" : "harnesses"
    }. Try again later.`;
  }

  return {
    enabled: enabled && hostId !== null,
    hidden,
    checking: checkLatest && report.isFetching,
    checkedAt: checkLatest && report.isSuccess && !hidden ? report.dataUpdatedAt : null,
    checkFailure,
    checkForUpdates: () => {
      if (checkLatest) void report.refetch();
      else setCheckLatest(true);
    },
    forHarness,
  };
}

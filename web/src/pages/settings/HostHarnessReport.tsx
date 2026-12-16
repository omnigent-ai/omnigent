import { useState } from "react";
import { Button } from "@/components/ui/button";
import { useUpdateHarness, useHarnessReport } from "@/hooks/useHarnessReport";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import {
  harnessReportInstalledLabel,
  harnessReportLatestLabel,
  harnessReportStatusLabel,
  type HarnessReportRow,
} from "@/lib/harnessReport";

interface BusyUpdate {
  harness: string;
  runningSessions: number | null;
}

/**
 * Installed versions of every harness on one host, with an Update button on each
 * row the host allows to update. Latest versions are looked up only after the user
 * clicks "Check for updates". Renders nothing while the `harness_install` feature
 * is off, or when the host predates the report.
 */
export function HostHarnessReport({ hostId }: { hostId: string | null }) {
  const info = useServerInfo();
  const enabled = isFeatureEnabled(info, "harness_install");
  const [checkLatest, setCheckLatest] = useState(false);
  const report = useHarnessReport(hostId, enabled, checkLatest);
  const update = useUpdateHarness(hostId ?? "");
  const [busy, setBusy] = useState<BusyUpdate | null>(null);
  const [failure, setFailure] = useState<string | null>(null);

  if (!enabled || hostId === null) return null;
  if (report.isSuccess && report.data === null) return null;

  const checkForUpdates = () => {
    if (checkLatest) {
      void report.refetch();
    } else {
      setCheckLatest(true);
    }
  };

  const runUpdate = (harness: string, force: boolean) => {
    setFailure(null);
    update.mutate(
      { harness, force },
      {
        onSuccess: (outcome) => {
          if (outcome.kind === "busy") {
            setBusy({ harness, runningSessions: outcome.runningSessions });
          } else {
            setBusy(null);
          }
        },
        onError: (error) => setFailure(error.message),
      },
    );
  };

  const rows = report.data?.harnesses ?? [];
  const checking = checkLatest && report.isFetching;

  return (
    <section aria-labelledby="host-harness-report-title" className="mb-6 flex flex-col gap-3">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <div>
          <h2 id="host-harness-report-title" className="text-base font-medium">
            Harness versions
          </h2>
          <p className="text-sm text-muted-foreground">
            Installed versions of each harness on this host.
          </p>
        </div>
        <Button size="sm" variant="outline" disabled={checking} onClick={checkForUpdates}>
          {checking ? "Checking…" : "Check for updates"}
        </Button>
      </div>

      {report.isPending ? <p className="text-sm">Loading versions…</p> : null}
      {report.isError ? (
        <p className="text-sm text-destructive">Couldn't load harness versions.</p>
      ) : null}

      {report.isSuccess ? (
        <table className="w-full text-left text-sm">
          <thead className="text-muted-foreground">
            <tr>
              <th className="py-2 font-normal">Harness</th>
              <th className="py-2 font-normal">Installed</th>
              <th className="py-2 font-normal">Minimum</th>
              <th className="py-2 font-normal">Latest</th>
              <th className="py-2 font-normal">Status</th>
              <th className="py-2 font-normal">
                <span className="sr-only">Actions</span>
              </th>
            </tr>
          </thead>
          <tbody>
            {rows.map((row) => (
              <ReportRow
                key={row.harness}
                row={row}
                pending={update.isPending && update.variables?.harness === row.harness}
                onUpdate={() => runUpdate(row.harness, false)}
              />
            ))}
          </tbody>
        </table>
      ) : null}

      {busy !== null ? (
        <div role="alert" className="flex flex-wrap items-center gap-3 text-sm">
          <span>
            {busy.runningSessions !== null
              ? `${busy.runningSessions} session${busy.runningSessions === 1 ? " is" : "s are"} running on this host.`
              : "Sessions are running on this host."}{" "}
            Update anyway?
          </span>
          <Button size="sm" variant="outline" onClick={() => runUpdate(busy.harness, true)}>
            Update anyway
          </Button>
        </div>
      ) : null}

      {failure !== null ? (
        <p role="alert" className="text-sm text-destructive">
          Update failed: {failure}
        </p>
      ) : null}
    </section>
  );
}

function ReportRow({
  row,
  pending,
  onUpdate,
}: {
  row: HarnessReportRow;
  pending: boolean;
  onUpdate: () => void;
}) {
  return (
    <tr className="border-t border-border">
      <td className="py-2">{row.display}</td>
      <td className="py-2 tabular-nums">{harnessReportInstalledLabel(row)}</td>
      <td className="py-2 tabular-nums">{row.minimum_version ?? "—"}</td>
      <td className="py-2 tabular-nums">{harnessReportLatestLabel(row)}</td>
      <td className="py-2">{harnessReportStatusLabel(row.status)}</td>
      <td className="py-2 text-right">
        {row.can_update ? (
          <Button size="sm" variant="outline" disabled={pending} onClick={onUpdate}>
            {pending ? "Updating…" : "Update"}
          </Button>
        ) : null}
      </td>
    </tr>
  );
}

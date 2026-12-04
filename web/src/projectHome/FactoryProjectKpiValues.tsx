import { useEffect, useState } from "react";
import { skipToken, useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import {
  factoryKeys,
  formatUtcDay,
  getFactoryKpiValues,
  type FactoryKpiValue,
  type FactoryKpiValueStatus,
} from "@/lib/factoryApi";
import { formatSessionCostUsd } from "@/lib/formatCost";
import { ApiError } from "@/lib/sessionsApi";

const STATUS: Record<FactoryKpiValueStatus, string> = {
  met: "Target met",
  missed: "Target missed",
  no_data: "No target comparison",
  unavailable: "Unavailable",
  not_measured: "Not measured",
};

const APPROXIMATION_REASONS = new Map([
  ["lossy_spend_collection", "Spend may miss usage."],
  ["cached_pr_snapshot", "Merged PRs come from saved records."],
  ["undated_prs_excluded", "PRs without a recorded merge date are excluded."],
]);

function valueText(value: number | null, metric: string): string {
  if (value === null) return "No value";
  if (metric.endsWith("_usd")) return formatSessionCostUsd(value);
  const text = value.toLocaleString();
  return metric.endsWith("_hours") ? `${text} hours` : text;
}

function ValueCard({ kpi }: { kpi: FactoryKpiValue }) {
  return (
    <section aria-label={kpi.name} className="space-y-3 rounded-lg border p-3">
      <h3 className="font-medium wrap-break-word">{kpi.name}</h3>
      <p className="text-sm text-muted-foreground">{kpi.why}</p>
      <p className="text-lg tabular-nums">{valueText(kpi.value, kpi.metric)}</p>
      <p className="text-sm">{STATUS[kpi.status] ?? "Unavailable"}</p>
      {kpi.target !== null && (
        <p className="text-sm">
          Target: {kpi.direction === "at_most" ? "At most" : "At least"}{" "}
          {valueText(kpi.target, kpi.metric)}
        </p>
      )}
      {kpi.sample_size !== null && (
        <p className="text-xs text-muted-foreground">Sample size: {kpi.sample_size}</p>
      )}
      {(kpi.unavailable_reason || kpi.not_measured_reason) && (
        <p className="text-sm text-muted-foreground">
          {kpi.unavailable_reason || kpi.not_measured_reason}
        </p>
      )}
      {kpi.trend && (
        <p className="text-xs text-muted-foreground">
          Last 7 completed days ({formatUtcDay(kpi.trend.first_day)} to{" "}
          {formatUtcDay(kpi.trend.last_day)} UTC): {valueText(kpi.trend.value, kpi.metric)} ·{" "}
          {STATUS[kpi.trend.status] ?? "Unavailable"}
        </p>
      )}
      {kpi.by_day.length > 0 && (
        <details>
          <summary className="cursor-pointer text-sm">Daily values</summary>
          <table
            aria-label={`${kpi.name} daily values`}
            className="mt-2 w-full text-left text-xs tabular-nums"
          >
            <thead>
              <tr>
                <th scope="col" className="p-1">
                  UTC date
                </th>
                <th scope="col" className="p-1">
                  Value
                </th>
              </tr>
            </thead>
            <tbody>
              {kpi.by_day.map((point) => (
                <tr key={point.day}>
                  <th scope="row" className="p-1 font-normal">
                    {formatUtcDay(point.day)}
                  </th>
                  <td className="p-1">{valueText(point.value, kpi.metric)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </details>
      )}
    </section>
  );
}

/** Mounted only after explicit Factory/beta availability; project Viewer reads only. */
export function FactoryProjectKpiValues({ projectId }: { projectId: string }) {
  const [open, setOpen] = useState(false);
  const [days, setDays] = useState(7);
  const client = useQueryClient();
  const refusalKey = ["factory", projectId, "kpi-values-refusal"] as const;
  type Refusal = "denied" | "history" | null;
  // A refusal covers every window and must survive navigation with the same cache.
  const refusal = useQuery({
    queryKey: refusalKey,
    queryFn: skipToken,
    initialData: null as Refusal,
    gcTime: Infinity,
  });
  const values = useQuery({
    queryKey: factoryKeys.kpiValues(projectId, days),
    queryFn: async ({ signal }) => {
      try {
        const data = await getFactoryKpiValues(projectId, days, signal);
        if (!signal.aborted) client.setQueryData(refusalKey, null);
        return data;
      } catch (error) {
        if (error instanceof ApiError && !signal.aborted) {
          const denied = [401, 403, 404].includes(error.status);
          const history = error.status === 409 && error.code === "kpi_history_limit";
          if (denied || history) {
            client.setQueryData<Refusal>(refusalKey, (current) =>
              denied || current === "denied" ? "denied" : "history",
            );
            // Older in-flight windows cannot restore availability after this refusal.
            void client.cancelQueries({
              queryKey: ["factory", projectId, "kpi-values"],
              predicate: (query) => query.queryKey[3] !== days,
            });
          }
        }
        throw error;
      }
    },
    enabled: open,
    retry: false,
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const denied = refusal.data === "denied";
  useEffect(() => {
    if (denied) setOpen(false);
  }, [denied]);
  if (denied) return null;
  const historyTooLarge = refusal.data === "history";
  const data = values.data;
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button variant="ghost" size="xs">
          KPI values · Beta
        </Button>
      </DialogTrigger>
      <DialogContent className="max-h-[85dvh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>Project KPI values · Beta</DialogTitle>
          <DialogDescription>
            Recorded values for project KPIs, through yesterday in UTC.
          </DialogDescription>
        </DialogHeader>
        <div className="flex items-center gap-2">
          <label htmlFor={`kpi-days-${projectId}`} className="text-sm">
            Window
          </label>
          <select
            id={`kpi-days-${projectId}`}
            value={days}
            onChange={(event) => setDays(Number(event.target.value))}
            className="rounded-md border bg-background p-1 text-sm"
          >
            <option value={7}>Last 7 completed days</option>
            <option value={30}>Last 30 completed days</option>
          </select>
          <Button
            variant="ghost"
            size="sm"
            disabled={values.isFetching}
            onClick={() => void values.refetch()}
          >
            Refresh values
          </Button>
        </div>
        {historyTooLarge ? (
          <p role="alert">
            This project's history is too large to calculate KPI values yet. The limit includes
            earlier days, so a shorter window will not resolve it.
          </p>
        ) : (
          values.isError && (
            <p role="alert">
              Could not update KPI values.
              {data ? " Previously loaded values remain below." : " Try Refresh values again."}
            </p>
          )
        )}
        {values.isPending ? (
          <p role="status">Loading KPI values…</p>
        ) : data && !historyTooLarge ? (
          <>
            <p className="text-xs text-muted-foreground">
              {formatUtcDay(data.first_day)} to {formatUtcDay(data.last_day)} UTC
            </p>
            {data.partial && (
              <p role="status" className="text-sm">
                Some source records could not be read and were excluded. Values may be incomplete.
              </p>
            )}
            {data.kpis.length === 0 ? (
              <p className="text-sm">No KPI values returned for this project.</p>
            ) : (
              <div className="grid gap-3 sm:grid-cols-2">
                {data.kpis.map((kpi) => (
                  <ValueCard key={kpi.name} kpi={kpi} />
                ))}
              </div>
            )}
            {data.approximate && (
              <div className="text-xs text-muted-foreground">
                <p>Values are approximate.</p>
                <ul className="list-disc pl-4">
                  {data.approximation_reasons.map((reason) => (
                    <li key={reason}>
                      {APPROXIMATION_REASONS.get(reason) ?? reason.replaceAll("_", " ")}
                    </li>
                  ))}
                </ul>
              </div>
            )}
          </>
        ) : null}
      </DialogContent>
    </Dialog>
  );
}

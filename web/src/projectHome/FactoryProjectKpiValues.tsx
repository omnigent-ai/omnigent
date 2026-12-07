import { useEffect, useState } from "react";
import { skipToken, useQuery, useQueryClient } from "@tanstack/react-query";
import { TargetIcon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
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
  type FactoryKpiValues,
} from "@/lib/factoryApi";
import { formatSessionCostUsd } from "@/lib/formatCost";
import { ApiError } from "@/lib/sessionsApi";
import { Spinner } from "@/components/ui/spinner";
import { cn } from "@/lib/utils";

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

function targetText(kpi: FactoryKpiValue): string | null {
  if (kpi.target === null) return null;
  const direction = kpi.direction === "at_most" ? "At most" : "At least";
  return `Target: ${direction} ${valueText(kpi.target, kpi.metric)}`;
}

function StatusBadge({ status }: { status: FactoryKpiValueStatus }) {
  return (
    <Badge
      variant={status === "missed" ? "destructive" : "secondary"}
      className={cn(
        "h-auto min-h-5 max-w-full whitespace-normal",
        status === "met" && "bg-success/10 text-success",
      )}
    >
      <span aria-hidden className="size-1.5 shrink-0 rounded-full bg-current" />
      {STATUS[status] ?? "Unavailable"}
    </Badge>
  );
}

function DailyValues({ kpi, label }: { kpi: FactoryKpiValue; label: string }) {
  if (kpi.by_day.length === 0) return null;
  return (
    <details className="border-t border-border/60 pt-3">
      <summary className="cursor-pointer rounded-sm text-sm text-muted-foreground hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none">
        Daily values
      </summary>
      <table
        aria-label={`${label} daily values`}
        className="mt-2 w-full text-left text-sm tabular-nums"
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
  );
}

function ValueCard({ kpi, label }: { kpi: FactoryKpiValue; label: string }) {
  const target = targetText(kpi);
  return (
    <section
      aria-label={label}
      className="flex min-w-0 flex-col gap-4 rounded-[16px] border border-border/60 bg-background p-3 shadow-sm"
    >
      <div className="flex flex-wrap items-start gap-2">
        <span className="flex size-9 shrink-0 items-center justify-center rounded-xl bg-primary/5 text-primary">
          <TargetIcon aria-hidden className="size-4" />
        </span>
        <div className="min-w-0 flex-1">
          <h3 className="text-sm font-medium wrap-break-word">{kpi.name}</h3>
          {target !== null && <p className="mt-1 text-sm text-muted-foreground">{target}</p>}
        </div>
        <StatusBadge status={kpi.status} />
      </div>
      <p className="text-sm leading-relaxed text-muted-foreground">{kpi.why}</p>
      <div className="mt-auto min-h-24 rounded-xl bg-muted/20 p-3">
        <p className="text-sm text-muted-foreground">Selected window</p>
        <p className="mt-2 text-3xl font-semibold tracking-tight tabular-nums">
          {valueText(kpi.value, kpi.metric)}
        </p>
      </div>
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
          Trend ({formatUtcDay(kpi.trend.first_day)} to {formatUtcDay(kpi.trend.last_day)} UTC):{" "}
          {valueText(kpi.trend.value, kpi.metric)} · {STATUS[kpi.trend.status] ?? "Unavailable"}
        </p>
      )}
      <DailyValues kpi={kpi} label={label} />
    </section>
  );
}

function ValuesBody({ data }: { data: FactoryKpiValues }) {
  const occurrences = new Map<string, number>();
  const cards = data.kpis.map((kpi) => {
    const identity = JSON.stringify([kpi.name, kpi.metric]);
    const occurrence = occurrences.get(identity) ?? 0;
    occurrences.set(identity, occurrence + 1);
    return { kpi, key: `${identity}:${occurrence}` };
  });
  if (data.readable === false) {
    return (
      <p role="alert">
        Saved KPI definitions cannot be read. Values are unavailable; the definitions have been
        preserved.
      </p>
    );
  }
  return (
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
        <div className="@container/kpi-values">
          <div className="grid grid-cols-1 items-stretch gap-4 @min-[40rem]/kpi-values:grid-cols-2">
            {cards.map(({ kpi, key }, index) => (
              <ValueCard
                key={key}
                kpi={kpi}
                label={
                  data.kpis.some(
                    (other, otherIndex) => otherIndex !== index && other.name === kpi.name,
                  )
                    ? `${kpi.name} (KPI ${index + 1})`
                    : kpi.name
                }
              />
            ))}
          </div>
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
  );
}

/** Mounted only after explicit Factory/beta availability; project Viewer reads only. */
export function FactoryProjectKpiValues({
  projectId,
  embedded = false,
  active = true,
  window,
}: {
  projectId: string;
  embedded?: boolean;
  active?: boolean;
  window?: { days: number; onChange: (days: number) => void };
}) {
  const [open, setOpen] = useState(false);
  const [localDays, setLocalDays] = useState(7);
  const days = window?.days ?? localDays;
  const setDays = window?.onChange ?? setLocalDays;
  const client = useQueryClient();
  const refusalKey = factoryKeys.kpiValuesRefusal(projectId);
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
            const currentQuery = client.getQueryCache().find({
              queryKey: factoryKeys.kpiValues(projectId, days),
              exact: true,
            });
            // A role's reads share the prefix but not this refusal, so they keep running.
            const projectKeyLength = factoryKeys.kpiValues(projectId, days).length;
            void client.cancelQueries({
              queryKey: factoryKeys.kpiValuesAll(projectId),
              predicate: (query) =>
                query !== currentQuery && query.queryKey.length === projectKeyLength,
            });
          }
        }
        throw error;
      }
    },
    enabled: (embedded ? active : open) && refusal.data !== "denied",
    retry: false,
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const denied = refusal.data === "denied";
  useEffect(() => {
    if (denied) setOpen(false);
  }, [denied]);
  if (denied)
    return embedded ? (
      <p role="status">KPIs are unavailable. Reload the page to check access again.</p>
    ) : null;
  const historyTooLarge = refusal.data === "history";
  const data = values.data;
  function renderBody() {
    if (values.isPending) return <p role="status">Loading KPI values…</p>;
    if (!data || historyTooLarge) return null;
    return <ValuesBody data={data} />;
  }
  const content = (
    <>
      <div className="flex flex-wrap items-center gap-2">
        {!window && (
          <>
            <label htmlFor={`kpi-days-${projectId}`} className="text-sm">
              Window
            </label>
            <select
              id={`kpi-days-${projectId}`}
              value={days}
              onChange={(event) => setDays(Number(event.target.value))}
              className="h-8 rounded-md border border-border/60 bg-background px-2 text-sm shadow-xs"
            >
              <option value={7}>Last 7 completed days</option>
              <option value={30}>Last 30 completed days</option>
            </select>
          </>
        )}
        {window && (
          <p className="text-xs text-muted-foreground">
            Last {days} days, through yesterday (UTC).
          </p>
        )}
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
      {renderBody()}
    </>
  );
  if (embedded) return <div className="space-y-4">{content}</div>;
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
        {content}
      </DialogContent>
    </Dialog>
  );
}

/** A role's own KPIs are read over a fixed week. */
export const ROLE_KPI_DAYS = 7;

/** Which approximations bear on a KPI, by the data its metric reads. */
const METRIC_APPROXIMATIONS: Record<string, readonly string[]> = {
  spend_usd: ["lossy_spend_collection"],
  spend_per_finished_ticket_usd: ["lossy_spend_collection"],
  merged_prs: ["cached_pr_snapshot", "undated_prs_excluded"],
};

/** A role's KPI at a glance: name, target, status and value, with its days folded away. */
function RoleKpiTile({ kpi, label }: { kpi: FactoryKpiValue; label: string }) {
  const target = targetText(kpi);
  const reason = kpi.unavailable_reason || kpi.not_measured_reason;
  return (
    <section
      aria-label={label}
      className="flex min-w-0 flex-col gap-1.5 rounded-lg border border-border/60 bg-background p-2.5"
    >
      <div className="flex flex-wrap items-start justify-between gap-2">
        <div className="min-w-0">
          <h5 className="text-sm font-medium wrap-break-word">{kpi.name}</h5>
          {target !== null && <p className="text-xs text-muted-foreground">{target}</p>}
        </div>
        <StatusBadge status={kpi.status} />
      </div>
      <p className="text-xl font-semibold tracking-tight tabular-nums">
        {valueText(kpi.value, kpi.metric)}
      </p>
      {reason && <p className="text-xs text-muted-foreground">{reason}</p>}
      <DailyValues kpi={kpi} label={label} />
    </section>
  );
}

function RoleValuesBody({ data }: { data: FactoryKpiValues }) {
  if (data.readable === false) {
    return (
      <p role="alert" className="text-sm">
        Saved KPI definitions cannot be read. Values are unavailable; the definitions have been
        preserved.
      </p>
    );
  }
  const partialNotice = data.partial && (
    <p role="status" className="text-sm">
      Some source records could not be read and were excluded. Values may be incomplete.
    </p>
  );
  // An unreadable definition comes back as an empty, partial read: say so, not "none yet".
  if (data.kpis.length === 0)
    return (
      <>
        {partialNotice}
        <p className="text-sm text-muted-foreground">
          {data.partial ? "No readable KPIs for this role." : "No KPIs for this role yet."}
        </p>
      </>
    );
  // Keyed by name and metric, counting repeats, as the Summary's cards are.
  const occurrences = new Map<string, number>();
  const tiles = data.kpis.map((kpi) => {
    const identity = JSON.stringify([kpi.name, kpi.metric]);
    const occurrence = occurrences.get(identity) ?? 0;
    occurrences.set(identity, occurrence + 1);
    return { kpi, key: `${identity}:${occurrence}` };
  });
  // Drop only the approximations known not to touch these measures; keep any others.
  const known = new Set(Object.values(METRIC_APPROXIMATIONS).flat());
  const relevant = new Set(data.kpis.flatMap((kpi) => METRIC_APPROXIMATIONS[kpi.metric] ?? []));
  const reasons = data.approximate
    ? data.approximation_reasons.filter((reason) => relevant.has(reason) || !known.has(reason))
    : [];
  return (
    <>
      {partialNotice}
      <div className="@container/role-kpis">
        <div className="grid grid-cols-1 gap-2 @min-[32rem]/role-kpis:grid-cols-2">
          {tiles.map(({ kpi, key }, index) => (
            <RoleKpiTile
              key={key}
              kpi={kpi}
              label={
                // Repeated names get their position, as the Summary's cards do.
                data.kpis.some(
                  (other, otherIndex) => otherIndex !== index && other.name === kpi.name,
                )
                  ? `${kpi.name} (KPI ${index + 1})`
                  : kpi.name
              }
            />
          ))}
        </div>
      </div>
      {(data.role_scope || reasons.length > 0) && (
        <ul className="list-disc pl-4 text-xs text-muted-foreground">
          {data.role_scope && (
            <li>
              Counts work by the role’s current assignees; past ownership isn’t reconstructed.
            </li>
          )}
          {reasons.map((reason) => (
            <li key={reason}>{APPROXIMATION_REASONS.get(reason) ?? reason.replaceAll("_", " ")}</li>
          ))}
        </ul>
      )}
    </>
  );
}

/**
 * One role's KPI values, for its pane in the Team. Mounted only with beta available. A
 * refusal stays with this role's read, so it never hides the project's own KPIs.
 */
export function FactoryRoleKpiValues({
  projectId,
  identityId,
}: {
  projectId: string;
  identityId: string;
}) {
  const values = useQuery({
    queryKey: factoryKeys.kpiValues(projectId, ROLE_KPI_DAYS, identityId),
    queryFn: ({ signal }) => getFactoryKpiValues(projectId, ROLE_KPI_DAYS, signal, identityId),
    retry: false,
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  if (values.isPending)
    return <Spinner className="size-5 text-muted-foreground" aria-label="Loading KPI values" />;
  if (values.isError) {
    const error = values.error;
    if (error instanceof ApiError && [401, 403, 404].includes(error.status))
      return <p className="text-sm text-muted-foreground">This role's KPIs are unavailable.</p>;
    if (error instanceof ApiError && error.status === 409 && error.code === "kpi_history_limit")
      return (
        <p role="alert" className="text-sm">
          This project's history is too large to calculate KPI values yet.
        </p>
      );
    return (
      <div role="alert" className="flex items-center gap-2 text-sm">
        Could not load this role's KPI values.
        <Button variant="outline" size="sm" onClick={() => void values.refetch()}>
          Try again
        </Button>
      </div>
    );
  }
  return <RoleValuesBody data={values.data} />;
}

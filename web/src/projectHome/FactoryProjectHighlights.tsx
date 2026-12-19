import { useEffect } from "react";
import { useQuery, useQueryClient } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  factoryKeys,
  formatMicroUsd,
  formatUtcDay,
  getFactorySpend,
  getFactoryTelemetry,
} from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";

const ACTIVITY = [
  ["ticket.filed", "Tickets filed"],
  ["session.started", "Sessions started"],
] as const;

function Coverage({ reasons }: { reasons: string[] }) {
  return (
    <>
      {reasons.includes("scan_limit") && (
        <p>The read limit was reached; some activity is not included.</p>
      )}
      {reasons.some((reason) => reason.startsWith("unreadable")) && (
        <p>Some recorded values could not be read and are excluded.</p>
      )}
      {reasons.some(
        (reason) =>
          !["lossy_collection", "scan_limit"].includes(reason) && !reason.startsWith("unreadable"),
      ) && (
        <p>
          Coverage limits:{" "}
          {reasons
            .filter(
              (reason) =>
                !["lossy_collection", "scan_limit"].includes(reason) &&
                !reason.startsWith("unreadable"),
            )
            .map((reason) => reason.replaceAll("_", " "))
            .join(", ")}
          .
        </p>
      )}
    </>
  );
}

function Range({ first, last }: { first: number; last: number }) {
  return (
    <p className="text-xs text-muted-foreground">
      {formatUtcDay(first)} to {formatUtcDay(last)} UTC
    </p>
  );
}

/** Uses recorded project totals; historical contributor metrics have no source yet. */
export function FactoryProjectHighlights({
  projectId,
  days,
  active,
}: {
  projectId: string;
  days: number;
  active: boolean;
}) {
  const client = useQueryClient();
  const refusalKey = factoryKeys.highlightsRefusal(projectId);
  const refusal = useQuery({
    queryKey: refusalKey,
    queryFn: () => false,
    enabled: false,
    initialData: false,
    gcTime: Infinity,
  });
  async function read<T>(fetch: () => Promise<T>): Promise<T> {
    try {
      return await fetch();
    } catch (error) {
      if (error instanceof ApiError && [401, 403, 404].includes(error.status)) {
        client.setQueryData(refusalKey, true);
      }
      throw error;
    }
  }
  const options = {
    enabled: active && !refusal.data,
    retry: false,
    staleTime: 60_000,
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  } as const;
  const spend = useQuery({
    ...options,
    queryKey: factoryKeys.spend(projectId, days),
    queryFn: () => read(() => getFactorySpend(projectId, days)),
  });
  const activity = useQuery({
    ...options,
    queryKey: factoryKeys.telemetry(projectId, days),
    queryFn: () => read(() => getFactoryTelemetry(projectId, days)),
  });
  const denied = [spend.error, activity.error].some(
    (error) => error instanceof ApiError && [401, 403, 404].includes(error.status),
  );
  // A shared query can fail through another section's observer, outside read().
  useEffect(() => {
    if (denied) client.setQueryData(factoryKeys.highlightsRefusal(projectId), true);
  }, [client, projectId, denied]);
  if (refusal.data || denied) {
    return <p role="status">Highlights are unavailable. Reload the page to check access again.</p>;
  }
  const money = spend.isError ? undefined : spend.data;
  const events = activity.isError ? undefined : activity.data;
  const dates = [
    ...new Set([
      ...(money?.by_day.map(({ day }) => day) ?? []),
      ...(events?.by_day.map(({ day }) => day) ?? []),
    ]),
  ].sort((a, b) => a - b);
  return (
    <div className="space-y-5">
      <p className="text-sm text-muted-foreground">
        Last {days} days, through today (UTC). KPI values use completed days, through yesterday.
      </p>
      <div className="grid gap-4 sm:grid-cols-2">
        <section aria-label="Recorded spend" className="space-y-2 rounded-lg border p-4">
          <h3 className="text-sm font-medium">Recorded spend</h3>
          {spend.isPending && <p role="status">Loading spend…</p>}
          {spend.isError && (
            <p role="status">
              Spend is not available.{" "}
              <Button variant="outline" size="sm" onClick={() => void spend.refetch()}>
                Retry spend
              </Button>
            </p>
          )}
          {money && (
            <>
              <p className="text-2xl tabular-nums">{formatMicroUsd(money.total_micros)}</p>
              <Range first={money.first_day} last={money.last_day} />
              {money.approximate && (
                <p className="text-xs text-muted-foreground">
                  Approximate recorded spend; some costs may be missing.
                </p>
              )}
              <div className="text-xs text-muted-foreground">
                <Coverage reasons={money.approximation_reasons} />
              </div>
            </>
          )}
        </section>
        <section aria-label="Recorded activity" className="space-y-2 rounded-lg border p-4">
          <h3 className="text-sm font-medium">Recorded activity</h3>
          {activity.isPending && <p role="status">Loading activity…</p>}
          {activity.isError && (
            <p role="status">
              Activity is not available.{" "}
              <Button variant="outline" size="sm" onClick={() => void activity.refetch()}>
                Retry activity
              </Button>
            </p>
          )}
          {events && (
            <>
              <dl className="space-y-2">
                {ACTIVITY.map(([key, label]) => (
                  <div key={key} className="flex justify-between gap-3 text-sm">
                    <dt>{label}</dt>
                    <dd className="tabular-nums">{(events.counts[key] ?? 0).toLocaleString()}</dd>
                  </div>
                ))}
              </dl>
              <Range first={events.first_day} last={events.last_day} />
              <p className="text-xs text-muted-foreground">
                Collected events, not unique people or completed work. Some activity may be missing.
              </p>
              <div className="text-xs text-muted-foreground">
                <Coverage reasons={events.reasons} />
              </div>
            </>
          )}
        </section>
      </div>
      <details className="rounded-lg border p-4">
        <summary className="cursor-pointer text-sm font-medium">Daily recorded values</summary>
        <p className="my-3 text-xs text-muted-foreground">
          The same coverage limits apply to daily values. Missing source days are not treated as
          zero.
        </p>
        <div className="overflow-x-auto">
          <table
            aria-label="Daily recorded values"
            className="w-full text-left text-sm tabular-nums"
          >
            <thead>
              <tr>
                <th scope="col" className="py-2">
                  Day (UTC)
                </th>
                <th scope="col">Spend</th>
                {ACTIVITY.map(([key, label]) => (
                  <th key={key} scope="col">
                    {label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {dates.map((day) => {
                const cost = money?.by_day.find((point) => point.day === day);
                const counts = events?.by_day.find((point) => point.day === day)?.counts;
                return (
                  <tr key={day} className="border-t">
                    <th scope="row" className="py-2 font-normal">
                      {formatUtcDay(day)}
                    </th>
                    <td>{cost ? formatMicroUsd(cost.micros) : "Not available"}</td>
                    {ACTIVITY.map(([key]) => (
                      <td key={key}>
                        {counts ? (counts[key] ?? 0).toLocaleString() : "Not available"}
                      </td>
                    ))}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      </details>
      <section
        aria-label="Metrics not available yet"
        className="space-y-2 text-sm text-muted-foreground"
      >
        <h3 className="font-medium text-foreground">Not available yet</h3>
        <p>
          Tickets shipped, merged PR totals and landed lines for this period are not available here.
          Recorded PR details are in Pull requests.
        </p>
        <p>
          People and agent activity tables are not available yet: historical contributor aggregates
          are not provided.
        </p>
      </section>
    </div>
  );
}

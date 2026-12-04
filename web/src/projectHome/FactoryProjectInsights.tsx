import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog";
import { factoryKeys, formatUtcDay, getFactoryTelemetry } from "@/lib/factoryApi";
import { ApiError } from "@/lib/sessionsApi";

const DAYS = 7;
const REFRESH_MS = 60_000;
const GROUPS = [
  {
    title: "Work started",
    metrics: [
      ["ticket.filed", "Tickets filed"],
      ["session.started", "Sessions started"],
    ],
  },
  {
    title: "Conversations",
    metrics: [
      ["message.sent", "Messages sent"],
      ["turn.ended", "Turns ended"],
    ],
  },
  {
    title: "Team",
    metrics: [
      ["role.created", "Roles created"],
      ["role.updated", "Role edits"],
      ["role.deleted", "Roles deleted"],
    ],
  },
  { title: "Board activity", metrics: [["board.read", "Board reads"]] },
] as const;

/** Read-only usage insights, offered only after the project's beta gate passes. */
export function FactoryProjectInsights({ projectId }: { projectId: string }) {
  const [open, setOpen] = useState(false);
  const telemetry = useQuery({
    queryKey: factoryKeys.telemetry(projectId, DAYS),
    queryFn: () => getFactoryTelemetry(projectId, DAYS),
    enabled: open,
    retry: false,
    staleTime: REFRESH_MS,
    refetchInterval: (query) => (query.state.error ? false : REFRESH_MS),
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  // Refused refreshes also discard previously shown metrics from the view.
  if (telemetry.error instanceof ApiError && [401, 403, 404].includes(telemetry.error.status))
    return null;
  const data = telemetry.data;
  const empty =
    data &&
    Object.values(data.counts).every((count) => count === 0) &&
    !data.reasons.some((reason) => ["unreadable_events", "scan_limit"].includes(reason));
  return (
    <Dialog open={open} onOpenChange={setOpen}>
      <DialogTrigger asChild>
        <Button variant="ghost" size="xs">
          Insights · Beta
        </Button>
      </DialogTrigger>
      <DialogContent className="max-h-[85vh] overflow-y-auto sm:max-w-xl">
        <DialogHeader>
          <DialogTitle>Project insights · last {DAYS} days · Beta</DialogTitle>
          <DialogDescription>
            Recorded activity in this project, including today (UTC).
          </DialogDescription>
        </DialogHeader>
        {telemetry.isPending ? (
          <p role="status">Loading insights…</p>
        ) : telemetry.isError ? (
          <div className="flex items-center gap-2">
            <p role="status">Insights unavailable</p>
            <Button variant="outline" size="sm" onClick={() => void telemetry.refetch()}>
              Retry insights
            </Button>
          </div>
        ) : (
          data && (
            <>
              <p className="text-xs text-muted-foreground">
                {formatUtcDay(data.first_day)} to {formatUtcDay(data.last_day)} UTC
              </p>
              {empty && <p className="text-sm">No activity recorded in this window.</p>}
              <div className="grid gap-3 sm:grid-cols-2">
                {GROUPS.map(({ title, metrics }) => (
                  <section key={title} aria-label={title} className="rounded-lg border p-3">
                    <h3 className="mb-3 text-sm font-medium">{title}</h3>
                    <dl className="space-y-2">
                      {metrics.map(([key, label]) => (
                        <div key={key} className="flex items-center justify-between gap-3 text-sm">
                          <dt className="text-muted-foreground">{label}</dt>
                          <dd className="tabular-nums">
                            {(data.counts[key] ?? 0).toLocaleString()}
                          </dd>
                        </div>
                      ))}
                    </dl>
                  </section>
                ))}
              </div>
              {data.approximate && (
                <p className="text-xs text-muted-foreground">
                  Approximate counts of collected events; some activity may be missing. These are
                  not an audit log, unique people, or measures of completed work.
                </p>
              )}
              {data.reasons.includes("unreadable_events") && (
                <p className="text-xs text-muted-foreground">
                  Some recorded activity could not be read and is excluded.
                </p>
              )}
              {data.reasons.includes("scan_limit") && (
                <p className="text-xs text-muted-foreground">
                  The read limit was reached; some activity is not included.
                </p>
              )}
            </>
          )
        )}
      </DialogContent>
    </Dialog>
  );
}

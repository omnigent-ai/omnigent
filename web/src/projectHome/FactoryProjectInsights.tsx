import { useState } from "react";
import { useQuery } from "@tanstack/react-query";
import { BotIcon, MessageSquareIcon, SquareKanbanIcon, UsersIcon } from "lucide-react";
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
import { cn } from "@/lib/utils";

const DAYS = 7;
export const INSIGHTS_DESCRIPTION = `Recorded project activity over the last ${DAYS} days, including today (UTC).`;
const REFRESH_MS = 60_000;
const GROUPS = [
  {
    title: "Work started",
    icon: SquareKanbanIcon,
    metrics: [
      ["ticket.filed", "Tickets filed"],
      ["session.started", "Sessions started"],
    ],
  },
  {
    title: "Conversations",
    icon: MessageSquareIcon,
    metrics: [
      ["message.sent", "Messages sent"],
      ["turn.ended", "Turns ended"],
    ],
  },
  {
    title: "Team",
    icon: UsersIcon,
    metrics: [
      ["role.created", "Roles created"],
      ["role.updated", "Role edits"],
      ["role.deleted", "Roles deleted"],
    ],
  },
  { title: "Board activity", icon: BotIcon, metrics: [["board.read", "Board reads"]] },
] as const;

/** Read-only usage insights, offered only after the project's beta gate passes. */
export function FactoryProjectInsights({
  projectId,
  embedded = false,
  active = true,
}: {
  projectId: string;
  embedded?: boolean;
  active?: boolean;
}) {
  const [open, setOpen] = useState(false);
  const [refused, setRefused] = useState(false);
  const telemetry = useQuery({
    queryKey: factoryKeys.telemetry(projectId, DAYS),
    queryFn: () => getFactoryTelemetry(projectId, DAYS),
    enabled: (embedded ? active : open) && !refused,
    retry: false,
    staleTime: REFRESH_MS,
    refetchInterval: (query) => (query.state.error ? false : REFRESH_MS),
    refetchOnWindowFocus: false,
    refetchOnReconnect: false,
  });
  const denied =
    telemetry.error instanceof ApiError && [401, 403, 404].includes(telemetry.error.status);
  // Keep a restored permission or cache refresh from reopening a refused dialog.
  if (open && denied) setOpen(false);
  if (embedded && denied && !refused) setRefused(true);
  if (denied || (embedded && refused))
    return embedded ? (
      <p role="status">Insights are unavailable. Reload the page to check access again.</p>
    ) : null;
  const data = telemetry.data;
  const empty =
    data &&
    GROUPS.every(({ metrics }) => metrics.every(([key]) => (data.counts[key] ?? 0) === 0)) &&
    !data.reasons.some((reason) => ["unreadable_events", "scan_limit"].includes(reason));
  function renderBody() {
    if (telemetry.isPending) return <p role="status">Loading insights…</p>;
    if (telemetry.isError)
      return (
        <div className="flex items-center gap-2">
          <p role="status">Insights unavailable</p>
          <Button variant="outline" size="sm" onClick={() => void telemetry.refetch()}>
            Retry insights
          </Button>
        </div>
      );
    if (!data) return null;
    return (
      <>
        <p className="text-xs text-muted-foreground">
          {formatUtcDay(data.first_day)} to {formatUtcDay(data.last_day)} UTC
        </p>
        {empty && <p className="text-sm">No activity recorded for these metrics.</p>}
        <div className="@container/insight-panels">
          <div className="grid grid-cols-1 items-stretch gap-4 @xl/insight-panels:grid-cols-2">
            {GROUPS.map(({ title, icon: Icon, metrics }) => (
              <section
                key={title}
                aria-label={title}
                className="flex min-w-0 flex-col overflow-hidden rounded-[16px] border border-border/60 bg-background shadow-sm"
              >
                <div className="flex items-center gap-2 p-3">
                  <span className="flex size-9 shrink-0 items-center justify-center rounded-xl bg-primary/5 text-primary">
                    <Icon aria-hidden className="size-4" />
                  </span>
                  <h3 className="text-sm font-medium">{title}</h3>
                </div>
                <dl className="grid flex-1 auto-rows-fr grid-cols-2 gap-3 px-3 pb-3">
                  {metrics.map(([key, label], index) => (
                    <div
                      key={key}
                      className={cn(
                        "flex min-h-28 min-w-0 flex-col gap-3 rounded-xl bg-muted/20 p-3",
                        metrics.length % 2 === 1 && index === metrics.length - 1 && "col-span-2",
                      )}
                    >
                      <dt className="text-muted-foreground">{label}</dt>
                      <dd
                        className={cn(
                          "mt-auto leading-tight tabular-nums",
                          index === 0
                            ? "text-3xl font-semibold tracking-tight"
                            : "text-lg font-medium text-muted-foreground",
                        )}
                      >
                        {(data.counts[key] ?? 0).toLocaleString()}
                      </dd>
                    </div>
                  ))}
                </dl>
              </section>
            ))}
          </div>
        </div>
        {data.approximate && (
          <p className="text-xs text-muted-foreground">
            Approximate counts of collected events; some activity may be missing. These are not an
            audit log, unique people, or measures of completed work.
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
    );
  }
  if (embedded) return renderBody();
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
          <DialogDescription>{INSIGHTS_DESCRIPTION}</DialogDescription>
        </DialogHeader>
        {renderBody()}
      </DialogContent>
    </Dialog>
  );
}

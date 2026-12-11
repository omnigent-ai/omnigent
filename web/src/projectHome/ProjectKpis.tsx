import { SummarySectionHeader } from "./SummarySectionHeader";
import { useId, useState, type FormEvent } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { InfoIcon, TargetIcon, PencilIcon, PlusIcon, Trash2Icon } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import {
  PROJECT_KPIS_MAX,
  UNMEASURED_METRIC,
  formatKpiTarget,
  formatKpiValue,
  getProjectKpis,
  kpiDefinition,
  projectKpisKey,
  setProjectKpis,
  type KpiDirection,
  type KpiMetric,
  type KpiMetricId,
  type KpiStatus,
  type ProjectKpiDefinition,
  type ProjectKpiValue,
  type ProjectKpis,
} from "@/lib/projectKpisApi";
import type { ProjectStatusWindow } from "@/lib/projectStatusApi";

const KPI_WINDOW: ProjectStatusWindow = "7d";
import { formatUploadTime } from "@/lib/relativeTime";
import { cn } from "@/lib/utils";
import type { StatusItemMetric } from "@/lib/projectStatusItemsApi";
import { CHART_KEYS_HINT, useChartPointFocus } from "./chartPointFocus";
import type { StatusDrilldown } from "./ProjectStatusItems";
import { TicketError } from "./TicketControls";

const TIME_METRICS = new Set<KpiMetricId>([
  "time_to_merged_median_hours",
  "time_to_merged_p90_hours",
]);

/** The Summary's KPI section: one tile per KPI, who set them, and the owner's Edit. */
export function ProjectKpiTiles({
  projectId,
  onDrill,
  identityId,
  title = "KPIs",
  hideWhenEmpty = false,
}: {
  projectId: string;
  /** Opens the items behind a tile; project KPIs only. */
  onDrill?: (drilldown: StatusDrilldown) => void;
  /** Shows this role's KPIs, measured over its own tickets and sessions. */
  identityId?: string;
  title?: string;
  /** Renders nothing once loaded with no KPIs, e.g. for roles in a list. */
  hideWhenEmpty?: boolean;
}) {
  const [editing, setEditing] = useState(false);
  // Tiles always show the last 7 full days, whatever window the page shows.
  const kpis = useQuery({
    queryKey: projectKpisKey(projectId, KPI_WINDOW, identityId),
    queryFn: ({ signal }) => getProjectKpis(projectId, KPI_WINDOW, signal, identityId),
    staleTime: 30_000,
  });
  if (hideWhenEmpty && kpis.data?.kpis.length === 0) return null;
  const drill = identityId ? undefined : onDrill;
  return (
    <section
      aria-label={title}
      // Columns follow the space the tiles get (the Team dialog is much narrower than the page).
      className="@container/kpis"
      data-testid={identityId ? "role-kpi-slot" : "project-kpi-slot"}
    >
      <SummarySectionHeader
        inline={identityId !== undefined}
        title={title}
        about="Key measures of success over the last seven full days."
        actions={
          kpis.data?.can_edit && (
            <Button variant="outline" size="sm" onClick={() => setEditing(true)}>
              {kpis.data.kpis.length ? <PencilIcon aria-hidden /> : <PlusIcon aria-hidden />}
              {kpis.data.kpis.length ? "Edit" : "Add"}
            </Button>
          )
        }
      />
      {kpis.isPending ? (
        <Spinner aria-label="Loading KPIs" />
      ) : kpis.isError ? (
        <div className="space-y-2">
          <TicketError error={kpis.error} />
          <Button variant="ghost" size="sm" onClick={() => void kpis.refetch()}>
            Try again
          </Button>
        </div>
      ) : kpis.data.kpis.length === 0 ? (
        <p className="rounded-lg border border-dashed border-border/70 p-4 text-sm text-muted-foreground">
          {identityId
            ? kpis.data.can_edit
              ? "No KPIs yet. Add a few numbers that show whether this role is working; they count its own tickets and sessions."
              : "No KPIs yet. The project owner or its Lead sets them."
            : kpis.data.can_edit
              ? "No KPIs yet. Add 3 or 4 numbers that show whether this project is working."
              : "No KPIs yet. The project owner or its Lead sets them."}
        </p>
      ) : (
        <>
          <ul className="grid grid-cols-1 items-stretch gap-4 @lg/kpis:grid-cols-2">
            {kpis.data.kpis.map((kpi) => (
              <KpiTile key={kpi.position} kpi={kpi} onDrill={drill} />
            ))}
          </ul>
          <KpiFooter kpis={kpis.data} />
        </>
      )}
      {editing && kpis.data && (
        <ProjectKpisDialog
          projectId={projectId}
          identityId={identityId}
          title={title}
          current={kpis.data}
          onClose={() => setEditing(false)}
        />
      )}
    </section>
  );
}

/** "Just now" and "Today 2:41 PM" read mid-sentence as "just now", "today 2:41 PM". */
function lowerFirst(text: string): string {
  return /^(Just|Today|Yesterday)\b/.test(text) ? text[0].toLowerCase() + text.slice(1) : text;
}

function KpiFooter({ kpis }: { kpis: ProjectKpis }) {
  if (!kpis.updated_at) return null;
  const who = kpis.updated_by_session_id
    ? "the Lead"
    : (kpis.updated_by_user_id ?? "the project owner");
  return (
    <p
      className="mt-6 border-t border-border/60 pt-4 text-sm text-muted-foreground"
      data-testid="project-kpi-footer"
    >
      <span className="block">
        Set by {who}, {lowerFirst(formatUploadTime(kpis.updated_at))}.
      </span>
      <span className="block">
        Each tile covers the 7 full UTC days ending yesterday; today is shown separately.
      </span>
    </p>
  );
}

const STATUS_BADGE: Record<KpiStatus, { label: string; variant?: "secondary" | "destructive" }> = {
  met: { label: "On target", variant: "secondary" },
  missed: { label: "Off target", variant: "destructive" },
  no_data: { label: "No data yet" },
  unavailable: { label: "Not tracked here" },
  not_measured: { label: "Not measured yet" },
};

function StatusBadge({ status }: { status: KpiStatus }) {
  const badge = STATUS_BADGE[status];
  return (
    <Badge
      variant={badge.variant ?? "secondary"}
      className={cn(status === "met" && "bg-success/10 text-success")}
      data-testid="project-kpi-status"
    >
      <span aria-hidden className="size-1.5 shrink-0 rounded-full bg-current" />
      {badge.label}
    </Badge>
  );
}

export function KpiTile({
  kpi,
  onDrill,
}: {
  kpi: ProjectKpiValue;
  onDrill?: (drilldown: StatusDrilldown) => void;
}) {
  const trend = kpi.trend;
  const target = formatKpiTarget(kpi);
  const measured = kpi.metric !== UNMEASURED_METRIC && trend !== null;
  const status = measured ? trend.status : "not_measured";
  const sample = trend?.last_7_days_sample_size;
  return (
    <li
      className="flex min-w-0 flex-col gap-4 rounded-[16px] border border-border/60 bg-background p-3 shadow-sm"
      data-testid="project-kpi-tile"
    >
      <div className="flex items-center gap-2">
        <span className="flex size-9 shrink-0 items-center justify-center rounded-xl bg-primary/5 text-primary">
          <TargetIcon aria-hidden className="size-4" />
        </span>
        <div className="min-w-0 flex-1">
          <div className="flex items-start gap-1.5">
            <h3 className="text-sm leading-none font-medium text-pretty wrap-break-word">
              {kpi.name}
            </h3>
            <TooltipProvider>
              <Tooltip>
                <TooltipTrigger asChild>
                  <button
                    type="button"
                    aria-label={`About ${kpi.name}`}
                    className="inline-flex size-3.5 shrink-0 items-center justify-center rounded-full text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                  >
                    <InfoIcon aria-hidden className="size-3.5" />
                  </button>
                </TooltipTrigger>
                <TooltipContent className="max-w-80 text-sm">{kpi.why}</TooltipContent>
              </Tooltip>
            </TooltipProvider>
          </div>
          {target && <p className="text-sm leading-none text-muted-foreground">Target: {target}</p>}
        </div>
        <StatusBadge status={status} />
      </div>
      {measured ? (
        <>
          <div className="mt-auto flex min-h-24 items-end justify-between gap-3 rounded-xl bg-muted/20 p-3">
            <div>
              <p className="text-3xl font-semibold tracking-tight tabular-nums">
                {formatKpiValue(trend.last_7_days, kpi.unit)}
              </p>
              <p className="text-sm text-muted-foreground">
                Last 7 days
                {kpi.metric === "daily_active_humans" ? ", in this project" : ""}
                {TIME_METRICS.has(kpi.metric) && sample
                  ? `, from ${sample} ${sample === 1 ? "ticket" : "tickets"}`
                  : ""}
              </p>
            </div>
            <p className="text-right text-sm text-muted-foreground">
              Today so far
              <span className="block text-sm font-medium text-foreground tabular-nums">
                {formatKpiValue(trend.today, kpi.unit)}
              </span>
            </p>
          </div>
          <KpiBars kpi={kpi} />
          {onDrill && trend.status !== "unavailable" && (
            <Button
              variant="outline"
              size="sm"
              className="self-end"
              onClick={() =>
                onDrill({
                  label: kpi.name,
                  metric: kpi.metric as StatusItemMetric,
                  range: "trend",
                })
              }
            >
              See the items
            </Button>
          )}
        </>
      ) : (
        <p className="text-sm text-muted-foreground">
          {kpi.not_measured_reason || "There's no metric for it yet."}
        </p>
      )}
    </li>
  );
}

/** One bar per UTC day, oldest first; today's bar is lighter because it's still running. */
function KpiBars({ kpi }: { kpi: ProjectKpiValue }) {
  const days = kpi.trend?.days ?? [];
  const max = Math.max(0, ...days.map((day) => day.value ?? 0));
  const hintId = useId();
  const focus = useChartPointFocus(days.map((_, index) => index));
  return (
    <TooltipProvider delayDuration={0}>
      <span id={hintId} className="sr-only">
        {CHART_KEYS_HINT}
      </span>
      <div
        className="flex h-20 items-end gap-1"
        role="group"
        {...focus.group}
        aria-label={`${kpi.name} per day`}
        aria-describedby={hintId}
        data-testid="project-kpi-bars"
      >
        {days.map((day, index) => {
          const today = index === days.length - 1;
          const height = max > 0 && day.value ? Math.max(6, (day.value / max) * 100) : 0;
          return (
            <Tooltip key={day.day_utc}>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  {...focus.point(index)}
                  aria-label={`${day.day_utc}${today ? " (today)" : ""}: ${formatKpiValue(day.value, kpi.unit)}`}
                  className="group flex h-full min-w-0 flex-1 items-end rounded-sm bg-muted/20 transition-colors hover:bg-muted/60 focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring data-[state=delayed-open]:ring-2 data-[state=delayed-open]:ring-primary/50"
                >
                  <span
                    className={cn(
                      "pointer-events-none w-full rounded-sm bg-primary transition-opacity group-hover:opacity-100 group-focus-visible:opacity-100",
                      today && "opacity-40",
                    )}
                    style={{ height: `${height}%` }}
                  />
                </button>
              </TooltipTrigger>
              <TooltipContent className="max-w-72 text-sm">
                <p className="text-muted-foreground">
                  {new Date(`${day.day_utc}T00:00:00Z`).toLocaleDateString("en-US", {
                    month: "short",
                    day: "numeric",
                    year: "numeric",
                    timeZone: "UTC",
                  })}{" "}
                  · UTC
                </p>
                <p className="mt-1 font-medium">
                  {kpi.name}: {formatKpiValue(day.value, kpi.unit)}
                </p>
                <p className="mt-1 text-muted-foreground">
                  {today ? "Today · still in progress" : "Completed day"}
                </p>
              </TooltipContent>
            </Tooltip>
          );
        })}
      </div>
    </TooltipProvider>
  );
}

interface DraftKpi {
  /** Stable row key while editing. */
  key: number;
  name: string;
  metric: KpiMetricId;
  why: string;
  target: string;
  direction: KpiDirection;
  reason: string;
}

let nextDraftKey = 0;

function toDraft(kpi: ProjectKpiDefinition): DraftKpi {
  return {
    key: nextDraftKey++,
    name: kpi.name,
    metric: kpi.metric,
    why: kpi.why,
    target: kpi.target === null || kpi.target === undefined ? "" : String(kpi.target),
    direction: kpi.direction ?? "at_least",
    reason: kpi.not_measured_reason ?? "",
  };
}

function emptyDraft(): DraftKpi {
  return toDraft({ name: "", metric: "merged_prs", why: "" });
}

/** The draft as the server's definition, or the first problem to fix. */
export function draftToDefinition(draft: Omit<DraftKpi, "key">): ProjectKpiDefinition | string {
  const name = draft.name.trim();
  const why = draft.why.trim();
  if (!name) return "Give every KPI a name.";
  if (!why) return `Say why "${name}" matters.`;
  if (draft.metric === UNMEASURED_METRIC) {
    if (!draft.reason.trim()) return `Say why "${name}" isn't measured yet.`;
    return kpiDefinition({ name, why, metric: draft.metric, not_measured_reason: draft.reason });
  }
  const target = Number(draft.target);
  if (draft.target.trim() === "" || !Number.isFinite(target) || target < 0)
    return `Give "${name}" a target of zero or more.`;
  return kpiDefinition({ name, why, metric: draft.metric, target, direction: draft.direction });
}

function ProjectKpisDialog({
  projectId,
  identityId,
  title,
  current,
  onClose,
}: {
  projectId: string;
  identityId?: string;
  title: string;
  current: ProjectKpis;
  onClose: () => void;
}) {
  const [drafts, setDrafts] = useState<DraftKpi[]>(() =>
    current.kpis.length ? current.kpis.map(toDraft) : [emptyDraft()],
  );
  const [problem, setProblem] = useState<string | null>(null);
  const client = useQueryClient();
  const save = useMutation({
    mutationFn: (kpis: ProjectKpiDefinition[]) =>
      setProjectKpis(projectId, kpis, current.revision, KPI_WINDOW, identityId),
    onSuccess: (saved) => {
      client.setQueryData(projectKpisKey(projectId, KPI_WINDOW, identityId), saved);
      void client.invalidateQueries({ queryKey: projectKpisKey(projectId) });
      onClose();
    },
  });
  const busy = save.isPending;
  const update = (index: number, change: Partial<DraftKpi>) =>
    setDrafts((rows) => rows.map((row, at) => (at === index ? { ...row, ...change } : row)));
  const onSubmit = (event: FormEvent) => {
    event.preventDefault();
    const definitions = drafts.map(draftToDefinition);
    const first = definitions.find((entry) => typeof entry === "string");
    if (typeof first === "string") {
      setProblem(first);
      return;
    }
    setProblem(null);
    save.mutate(definitions as ProjectKpiDefinition[]);
  };
  return (
    <Dialog
      open
      onOpenChange={(open) => {
        if (!open && !busy) onClose();
      }}
    >
      <DialogContent className="max-h-[85dvh] overflow-y-auto sm:max-w-2xl">
        <DialogHeader>
          <DialogTitle>{identityId ? title : "Project KPIs"}</DialogTitle>
          <DialogDescription>
            Pick 3 or 4 numbers that show whether this project is working, each with a target.
            Saving keeps the earlier set in the history. Only you and the project&rsquo;s Lead can
            change them.
          </DialogDescription>
        </DialogHeader>
        <form onSubmit={onSubmit} className="flex flex-col gap-4">
          {drafts.map((draft, index) => (
            <KpiDraftFields
              key={draft.key}
              index={index}
              draft={draft}
              metrics={current.metrics}
              disabled={busy}
              onChange={(change) => update(index, change)}
              onRemove={() => setDrafts((rows) => rows.filter((_, at) => at !== index))}
            />
          ))}
          {drafts.length < PROJECT_KPIS_MAX && (
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="self-start"
              disabled={busy}
              onClick={() => setDrafts((rows) => [...rows, emptyDraft()])}
            >
              <PlusIcon aria-hidden />
              Add a KPI
            </Button>
          )}
          {problem && (
            <p className="text-sm text-destructive" role="alert">
              {problem}
            </p>
          )}
          <TicketError error={save.error} />
          <DialogFooter className="border-t-0 bg-transparent">
            <Button type="button" variant="ghost" onClick={onClose} disabled={busy}>
              Cancel
            </Button>
            <Button type="submit" loading={busy} data-testid="project-kpis-save">
              Save
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

function KpiDraftFields({
  index,
  draft,
  metrics,
  disabled,
  onChange,
  onRemove,
}: {
  index: number;
  draft: DraftKpi;
  metrics: KpiMetric[];
  disabled: boolean;
  onChange: (change: Partial<DraftKpi>) => void;
  onRemove: () => void;
}) {
  const label = (field: string) => `KPI ${index + 1} ${field}`;
  const unmeasured = draft.metric === UNMEASURED_METRIC;
  const unit = metrics.find((metric) => metric.id === draft.metric)?.unit;
  return (
    <fieldset
      className="grid gap-2 rounded-lg border border-border/60 p-3 sm:grid-cols-2"
      disabled={disabled}
    >
      <legend className="sr-only">KPI {index + 1}</legend>
      <Input
        aria-label={label("name")}
        placeholder="Name, e.g. Weekly PRs"
        value={draft.name}
        maxLength={80}
        onChange={(event) => onChange({ name: event.target.value })}
      />
      <Select
        value={draft.metric}
        onValueChange={(metric) => onChange({ metric: metric as KpiMetricId })}
      >
        <SelectTrigger aria-label={label("metric")} className="w-full">
          <SelectValue />
        </SelectTrigger>
        <SelectContent>
          {metrics.map((metric) => (
            <SelectItem key={metric.id} value={metric.id}>
              {metric.label}
            </SelectItem>
          ))}
          <SelectItem value={UNMEASURED_METRIC}>Not measured yet</SelectItem>
        </SelectContent>
      </Select>
      <Input
        aria-label={label("why it matters")}
        placeholder="Why it matters"
        className="sm:col-span-2"
        value={draft.why}
        maxLength={500}
        onChange={(event) => onChange({ why: event.target.value })}
      />
      {unmeasured ? (
        <Input
          aria-label={label("reason it isn't measured")}
          placeholder="Why it isn't measured yet"
          className="sm:col-span-2"
          value={draft.reason}
          maxLength={300}
          onChange={(event) => onChange({ reason: event.target.value })}
        />
      ) : (
        <>
          <Select
            value={draft.direction}
            onValueChange={(direction) => onChange({ direction: direction as KpiDirection })}
          >
            <SelectTrigger aria-label={label("direction")} className="w-full">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="at_least">At least</SelectItem>
              <SelectItem value="at_most">At most</SelectItem>
            </SelectContent>
          </Select>
          <Input
            aria-label={label("target")}
            placeholder={
              unit === "usd" ? "Target in dollars" : unit === "hours" ? "Target in hours" : "Target"
            }
            inputMode="decimal"
            value={draft.target}
            onChange={(event) => onChange({ target: event.target.value })}
          />
        </>
      )}
      <Button
        type="button"
        variant="ghost"
        size="sm"
        className="justify-self-start text-muted-foreground sm:col-span-2"
        onClick={onRemove}
      >
        <Trash2Icon aria-hidden />
        Remove
      </Button>
    </fieldset>
  );
}

import { useQuery } from "@tanstack/react-query";
import { useId, useState } from "react";
import { InfoIcon } from "lucide-react";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import type { ProjectStatusWindow } from "@/lib/projectStatusApi";
import type { StatusItemMetric } from "@/lib/projectStatusItemsApi";
import {
  getProjectStatusTrends,
  projectStatusTrendsKey,
  type ProjectStatusTrendDay,
  type ProjectStatusTrends,
} from "@/lib/projectTrendsApi";
import { CHART_KEYS_HINT, useChartPointFocus } from "./chartPointFocus";
import type { StatusDrilldown } from "./ProjectStatusItems";

type TrendField = Exclude<keyof ProjectStatusTrendDay, "day_utc">;

const UTC_DAY = new Intl.DateTimeFormat("en-US", {
  month: "short",
  day: "numeric",
  year: "numeric",
  timeZone: "UTC",
});
/** A bucket's UTC day as people read it, e.g. "Dec 4, 2026". */
const readableDay = (day: string) => UTC_DAY.format(new Date(`${day}T00:00:00Z`));

const CALCULATIONS: Record<TrendField, string> = {
  tickets_filed:
    "Distinct project tickets created in each period, grouped by creation time. The total sums the period counts.",
  tickets_finished:
    "Distinct tickets moved into a done stage in each period. Tickets created already complete and tickets currently cancelled are excluded. A ticket can count in multiple periods if shipped again; the total sums those period counts.",
  open_tickets:
    "Tickets outside completed stages at the end of each period, reconstructed from stage history. Reopened tickets count as open again. The headline shows the latest count, not a sum.",
  changes_landed:
    "Distinct commits from tickets currently at or past the landed stage, excluding cancelled stages. Uses the verified commit, or the approved commit if none is verified, dated by the latest move into the landed range. Shared commits count once per period; the total sums period counts.",
  prs_merged:
    "Distinct pull requests from the project's merged-PR source, grouped by merge time. Pull requests without a recorded merge time cannot be placed on the chart. The total sums the period counts.",
  spend_usd:
    "Recorded project session spend in US dollars, summed by UTC day within each period. The total sums the displayed periods. Rolling windows include the daily spend for each UTC day they touch.",
};

interface TrendChart {
  field: TrendField;
  title: string;
  /** What the chart's headline number is: the window's sum, or the latest bucket's value. */
  headline: "sum" | "latest";
  metric?: StatusItemMetric;
  money?: boolean;
}

/** Which charts a project gets: changes landed where it lands commits, else PRs merged. */
export function trendCharts(trends: ProjectStatusTrends): TrendChart[] {
  const landed = trends.days.some((day) => day.changes_landed !== null);
  const charts: TrendChart[] = [
    {
      field: "tickets_filed",
      title: "Tickets filed",
      headline: "sum",
      metric: "tickets_submitted",
    },
    {
      field: "tickets_finished",
      title: "Tickets shipped",
      headline: "sum",
      metric: "tickets_shipped",
    },
    { field: "open_tickets", title: "Open tickets", headline: "latest" },
    landed
      ? {
          field: "changes_landed",
          title: "Changes landed",
          headline: "sum",
          metric: "changes_landed",
        }
      : { field: "prs_merged", title: "PRs merged", headline: "sum", metric: "merged_prs" },
    { field: "spend_usd", title: "Spend", headline: "sum", metric: "spend_usd", money: true },
  ];
  return charts.filter((chart) => trends.days.some((day) => day[chart.field] !== null));
}

function format(value: number | null, money?: boolean): string {
  if (value === null) return "—";
  return money
    ? new Intl.NumberFormat("en-US", { style: "currency", currency: "USD" }).format(value)
    : new Intl.NumberFormat("en-US").format(value);
}

function headlineValue(chart: TrendChart, days: ProjectStatusTrendDay[]): number | null {
  if (chart.headline === "latest") return days.at(-1)?.[chart.field] ?? null;
  return days.reduce((sum, day) => sum + (day[chart.field] ?? 0), 0);
}

function Chart({
  chart,
  trends,
  onDrill,
}: {
  chart: TrendChart;
  trends: ProjectStatusTrends;
  onDrill: (drilldown: StatusDrilldown) => void;
}) {
  const { days } = trends;
  const [activeIndex, setActiveIndex] = useState<number | null>(null);
  const tooltipId = useId();
  const hintId = useId();
  const focus = useChartPointFocus(
    days.flatMap((day, index) => (day[chart.field] === null ? [] : [index])),
  );
  const activeDay = activeIndex === null ? undefined : days[activeIndex];
  const activeHorizontal =
    activeIndex === null
      ? 0
      : days.length === 1
        ? 200
        : 8 + (activeIndex / (days.length - 1)) * 384;
  const max = Math.max(0, ...days.map((day) => day[chart.field] ?? 0));
  const unit = trends.bucket === "week" ? "week of " : "";
  const summary =
    chart.headline === "latest"
      ? `${format(headlineValue(chart, days))} now`
      : `${format(headlineValue(chart, days), chart.money)} total`;
  const drill = chart.metric
    ? () => onDrill({ label: chart.title, metric: chart.metric!, range: trends.window })
    : undefined;
  return (
    <figure className="flex flex-col gap-2 overflow-hidden rounded-[16px] border border-border/60 bg-background">
      <figcaption className="flex min-h-14 items-center justify-between gap-3 p-3 text-sm">
        <span className="flex min-w-0 items-center gap-1.5 font-medium text-foreground">
          {chart.title}
          <TooltipProvider>
            <Tooltip>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  aria-label={`How ${chart.title} is calculated`}
                  className="inline-flex size-6 shrink-0 items-center justify-center rounded-full text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                >
                  <InfoIcon aria-hidden className="size-4" />
                </button>
              </TooltipTrigger>
              <TooltipContent className="max-w-80 text-sm">
                {CALCULATIONS[chart.field]} All periods use UTC. Ranges longer than 90 days use
                seven-day buckets; shorter ranges use daily buckets. The current period is
                incomplete.
              </TooltipContent>
            </Tooltip>
          </TooltipProvider>
        </span>
        {drill ? (
          <button
            type="button"
            className="shrink-0 rounded-md bg-muted/50 px-2 py-1 text-sm font-medium text-foreground tabular-nums transition-colors hover:bg-muted focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
            aria-label={`${chart.title}: ${summary}. Show the items behind it`}
            onClick={drill}
          >
            {summary}
          </button>
        ) : (
          <span className="shrink-0 rounded-md bg-muted/50 px-2 py-1 text-sm font-medium text-foreground tabular-nums">
            {summary}
          </span>
        )}
      </figcaption>
      {max === 0 ? (
        <p className="mx-3 flex h-40 items-center justify-center rounded-md bg-muted/40 text-sm text-muted-foreground">
          Nothing in this window
        </p>
      ) : (
        <div className="relative mx-3">
          <svg
            viewBox="0 0 400 160"
            preserveAspectRatio="none"
            className="h-40 w-full overflow-visible text-primary"
            role="group"
            onPointerMove={(event) => {
              const bounds = event.currentTarget.getBoundingClientRect();
              if (!bounds.width) return;
              const position = (((event.clientX - bounds.left) / bounds.width) * 400 - 8) / 384;
              setActiveIndex(
                Math.max(0, Math.min(days.length - 1, Math.round(position * (days.length - 1)))),
              );
            }}
            onPointerLeave={() => setActiveIndex(null)}
            {...focus.group}
            aria-label={`${chart.title} per ${trends.bucket}`}
            aria-describedby={hintId}
            data-testid="project-trend-line"
          >
            {[8, 80, 152].map((position) => (
              <line
                key={position}
                x1="8"
                x2="392"
                y1={position}
                y2={position}
                className="stroke-border/60"
                vectorEffect="non-scaling-stroke"
              />
            ))}
            <path
              d={days
                .map((day, index) => {
                  const value = day[chart.field];
                  if (value === null) return "";
                  const horizontal =
                    days.length === 1 ? 200 : 8 + (index / (days.length - 1)) * 384;
                  const vertical = 152 - (value / max) * 144;
                  const command = index === 0 || days[index - 1][chart.field] === null ? "M" : "L";
                  return `${command}${horizontal},${vertical}`;
                })
                .join(" ")}
              fill="none"
              stroke="currentColor"
              strokeWidth="2"
              strokeLinecap="round"
              strokeLinejoin="round"
              vectorEffect="non-scaling-stroke"
            />
            {activeDay && (
              <line
                x1={activeHorizontal}
                x2={activeHorizontal}
                y1="8"
                y2="152"
                stroke="currentColor"
                strokeDasharray="4 4"
                opacity="0.6"
                vectorEffect="non-scaling-stroke"
                data-testid="project-trend-guide"
              />
            )}
            {days.map((day, index) => {
              const value = day[chart.field];
              if (value === null) return null;
              const horizontal = days.length === 1 ? 200 : 8 + (index / (days.length - 1)) * 384;
              const vertical = 152 - (value / max) * 144;
              // A zero-length round-capped line stays a round dot however far the chart stretches.
              return (
                <line
                  key={day.day_utc}
                  x1={horizontal}
                  x2={horizontal}
                  y1={vertical}
                  y2={vertical}
                  stroke="currentColor"
                  strokeWidth={activeIndex === index ? 10 : 6}
                  strokeLinecap="round"
                  vectorEffect="non-scaling-stroke"
                  opacity={activeIndex === index ? 1 : index === days.length - 1 ? 0.5 : 1}
                  {...focus.point(index)}
                  role="img"
                  aria-label={`${unit}${readableDay(day.day_utc)}: ${format(value, chart.money)}`}
                  aria-describedby={activeIndex === index ? tooltipId : undefined}
                  onFocus={() => setActiveIndex(index)}
                  onBlur={() => setActiveIndex(null)}
                >
                  <title>{`${unit}${readableDay(day.day_utc)}${index === days.length - 1 ? " (so far)" : ""}: ${format(value, chart.money)}`}</title>
                </line>
              );
            })}
          </svg>
          <span id={hintId} className="sr-only">
            {CHART_KEYS_HINT}
          </span>
          {activeDay && (
            <div
              id={tooltipId}
              role="tooltip"
              className="pointer-events-none absolute top-2 z-10 max-w-[90%] rounded-lg border border-border bg-popover p-3 text-sm text-popover-foreground shadow-md"
              style={
                activeHorizontal > 200
                  ? { right: `${100 - activeHorizontal / 4}%` }
                  : { left: `${activeHorizontal / 4}%` }
              }
            >
              <p className="text-muted-foreground">
                {unit}
                {readableDay(activeDay.day_utc)} · UTC
              </p>
              <p className="mt-1 font-medium">
                {chart.title}: {format(activeDay[chart.field], chart.money)}
              </p>
              <p className="mt-1 text-muted-foreground">
                {activeIndex === days.length - 1
                  ? "Current period · still in progress"
                  : trends.bucket === "week"
                    ? "Seven-day period"
                    : "Daily value"}
              </p>
            </div>
          )}
        </div>
      )}
      <p className="flex justify-between px-3 pb-3 text-sm text-muted-foreground tabular-nums">
        <span>{days[0] ? readableDay(days[0].day_utc) : null}</span>
        <span>{trends.bucket === "week" ? "this week" : "today"}</span>
      </p>
    </figure>
  );
}

/** The Status section's trend charts, over the same window as its numbers. */
export function ProjectTrends({
  projectId,
  statusWindow,
  onDrill,
}: {
  projectId: string;
  statusWindow: ProjectStatusWindow;
  onDrill: (drilldown: StatusDrilldown) => void;
}) {
  const trends = useQuery({
    queryKey: projectStatusTrendsKey(projectId, statusWindow),
    queryFn: ({ signal }) => getProjectStatusTrends(projectId, statusWindow, signal),
  });
  if (!trends.data) return null;
  const charts = trendCharts(trends.data);
  return (
    <div className="grid grid-cols-1 gap-4 sm:grid-cols-2" aria-label="Trends" role="group">
      {charts.map((chart) => (
        <Chart key={chart.field} chart={chart} trends={trends.data} onDrill={onDrill} />
      ))}
    </div>
  );
}

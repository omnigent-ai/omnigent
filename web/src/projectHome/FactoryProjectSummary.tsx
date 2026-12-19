import { useState } from "react";
import {
  BarChart3Icon,
  CoinsIcon,
  GitPullRequestIcon,
  SparklesIcon,
  TargetIcon,
} from "lucide-react";
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { Link, useLocation } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { FactoryProjectInsights, INSIGHTS_DESCRIPTION } from "./FactoryProjectInsights";
import { FactoryProjectKpiValues } from "./FactoryProjectKpiValues";
import { FactoryProjectKpis } from "./FactoryProjectKpis";
import { FactoryProjectPrMetrics } from "./FactoryProjectPrMetrics";
import { teamAccess } from "./FactoryTeamDialog";
import { FactoryProjectHighlights } from "./FactoryProjectHighlights";
import { FactoryProjectSpendBreakdown } from "./FactoryProjectSpendBreakdown";

const SECTIONS = [
  {
    key: "spend",
    label: "Spend breakdown",
    icon: CoinsIcon,
    about: "Saved approximate spend allocations by role or ticket, with fixed snapshot dates.",
  },
  {
    key: "highlights",
    label: "Highlights",
    icon: SparklesIcon,
    about: "Recorded project spend and activity, with daily values and coverage limits.",
  },
  {
    key: "kpis",
    label: "KPIs",
    icon: TargetIcon,
    about: "Recorded values for project KPIs, through yesterday in UTC.",
  },
  {
    key: "insights",
    label: "Insights",
    icon: BarChart3Icon,
    about: INSIGHTS_DESCRIPTION,
  },
  {
    key: "prs",
    label: "Pull requests",
    icon: GitPullRequestIcon,
    about: "Recorded merged PRs and separate caller-reported commit counts.",
  },
] as const;

/** The windows the KPIs, Highlights and Spend sections read. */
const SUMMARY_WINDOWS = [
  { days: 7, label: "Last 7 days" },
  { days: 30, label: "Last 30 days" },
] as const;

/** Section state survives navigation; only the visible section starts reads. */
export function FactoryProjectSummary({
  projectId,
  permissionLevel,
  owner,
  active,
}: {
  projectId: string;
  permissionLevel: number;
  owner: boolean;
  active: boolean;
}) {
  const { pathname, search } = useLocation();
  const [days, setDays] = useState(7);
  const requested = new URLSearchParams(search).get("section");
  const selected = SECTIONS.find(({ key }) => key === requested)?.key ?? "kpis";
  return (
    <div
      className="@container/summary mx-auto flex min-h-0 w-full max-w-6xl flex-1 flex-col overflow-hidden px-4 pt-6 pb-4"
      data-testid="factory-project-summary"
    >
      <div className="flex min-h-0 flex-1 flex-col gap-5 @min-[48rem]/summary:flex-row @min-[48rem]/summary:gap-10">
        <nav aria-label="Summary sections" className="shrink-0 py-2 @min-[48rem]/summary:w-48">
          <ul className="flex gap-1.5 overflow-x-auto @min-[48rem]/summary:flex-col @min-[48rem]/summary:gap-px">
            {SECTIONS.map(({ key, label, icon: Icon }) => {
              const next = new URLSearchParams(search);
              if (key === "kpis") next.delete("section");
              else next.set("section", key);
              return (
                <li key={key} className="shrink-0">
                  <Link
                    to={`${pathname}?${next}`}
                    aria-current={selected === key ? "page" : undefined}
                    className={cn(
                      "flex items-center gap-2 rounded-full border px-3 py-1 text-xs whitespace-nowrap transition-colors focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none @min-[48rem]/summary:rounded-md @min-[48rem]/summary:border-0 @min-[48rem]/summary:px-2 @min-[48rem]/summary:py-1.5 @min-[48rem]/summary:text-sm",
                      selected === key
                        ? "border-transparent bg-[var(--sidebar-active)] font-medium text-[var(--sidebar-active-foreground)]"
                        : "border-border text-muted-foreground hover:bg-muted hover:text-foreground",
                    )}
                  >
                    <Icon
                      aria-hidden
                      className="hidden size-4 shrink-0 @min-[48rem]/summary:block"
                    />
                    {label}
                  </Link>
                </li>
              );
            })}
          </ul>
        </nav>
        <div className="min-h-0 min-w-0 flex-1 overflow-y-auto pr-1 pb-4 [scrollbar-gutter:stable]">
          {(selected === "kpis" || selected === "highlights" || selected === "spend") && (
            <div className="flex flex-wrap items-center gap-2">
              <label htmlFor={`summary-days-${projectId}`} className="text-sm">
                Window
              </label>
              <Select
                value={String(days)}
                onValueChange={(value) => setDays(Number(value))}
                componentId="factory_summary.window"
                valueHasNoPii
              >
                <SelectTrigger id={`summary-days-${projectId}`} size="sm">
                  <SelectValue />
                </SelectTrigger>
                <SelectContent position="popper" align="start">
                  {SUMMARY_WINDOWS.map((option) => (
                    <SelectItem key={option.days} value={String(option.days)}>
                      {option.label}
                    </SelectItem>
                  ))}
                </SelectContent>
              </Select>
            </div>
          )}
          {SECTIONS.map(({ key, label, about }) => (
            <section
              key={key}
              aria-label={label}
              hidden={selected !== key}
              className={cn("space-y-5", selected !== key && "hidden")}
            >
              <header className="flex min-h-16 flex-wrap items-start justify-between gap-3 pb-1">
                <div>
                  <h2 className="text-lg font-medium">{label} · Beta</h2>
                  <p className="mt-1 max-w-xl text-sm leading-relaxed text-muted-foreground">
                    {about}
                  </p>
                </div>
                {key === "kpis" && (
                  <FactoryProjectKpis
                    projectId={projectId}
                    access={teamAccess(owner, permissionLevel)}
                    active={active && selected === key}
                  />
                )}
              </header>
              {key === "spend" && (
                <FactoryProjectSpendBreakdown
                  projectId={projectId}
                  days={days}
                  permissionLevel={permissionLevel}
                  active={active && selected === key}
                />
              )}
              {key === "highlights" && (
                <FactoryProjectHighlights
                  projectId={projectId}
                  days={days}
                  active={active && selected === key}
                />
              )}
              {key === "kpis" && (
                <FactoryProjectKpiValues
                  projectId={projectId}
                  embedded
                  window={{ days, onChange: setDays }}
                  active={active && selected === key}
                />
              )}
              {key === "insights" && (
                <FactoryProjectInsights
                  projectId={projectId}
                  embedded
                  active={active && selected === key}
                />
              )}
              {key === "prs" && (
                <FactoryProjectPrMetrics
                  projectId={projectId}
                  permissionLevel={permissionLevel}
                  embedded
                  active={active && selected === key}
                />
              )}
            </section>
          ))}
        </div>
      </div>
    </div>
  );
}

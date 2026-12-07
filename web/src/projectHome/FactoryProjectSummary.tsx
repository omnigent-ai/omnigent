import { BarChart3Icon, GitPullRequestIcon, TargetIcon } from "lucide-react";
import { Link, useLocation } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { FactoryProjectInsights, INSIGHTS_DESCRIPTION } from "./FactoryProjectInsights";
import { FactoryProjectKpiValues } from "./FactoryProjectKpiValues";
import { FactoryProjectKpis } from "./FactoryProjectKpis";
import { FactoryProjectPrMetrics } from "./FactoryProjectPrMetrics";
import { teamAccess } from "./FactoryTeamDialog";

const SECTIONS = [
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
  const requested = new URLSearchParams(search).get("section");
  const selected = SECTIONS.find(({ key }) => key === requested)?.key ?? "kpis";
  return (
    <div
      className="@container/summary mx-auto flex min-h-0 w-full max-w-6xl flex-1 flex-col px-4 pb-4"
      data-testid="factory-project-summary"
    >
      <div className="flex min-h-0 flex-1 flex-col gap-5 @min-[48rem]/summary:flex-row @min-[48rem]/summary:gap-10">
        <nav aria-label="Summary sections" className="shrink-0 @min-[48rem]/summary:w-44">
          <ul className="flex gap-1 overflow-x-auto @min-[48rem]/summary:flex-col">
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
                      "flex items-center gap-2 rounded-md px-3 py-2 text-sm whitespace-nowrap focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
                      selected === key
                        ? "bg-muted font-medium"
                        : "text-muted-foreground hover:bg-muted hover:text-foreground",
                    )}
                  >
                    <Icon aria-hidden className="size-4" />
                    {label}
                  </Link>
                </li>
              );
            })}
          </ul>
        </nav>
        <div className="min-h-0 min-w-0 flex-1 overflow-y-auto">
          {SECTIONS.map(({ key, label, about }) => (
            <section
              key={key}
              aria-label={label}
              hidden={selected !== key}
              className={cn("space-y-5", selected !== key && "hidden")}
            >
              <header className="flex flex-wrap items-start justify-between gap-3">
                <div>
                  <h2 className="text-lg font-medium">{label} · Beta</h2>
                  <p className="mt-1 text-sm text-muted-foreground">{about}</p>
                </div>
                {key === "kpis" && (
                  <FactoryProjectKpis
                    projectId={projectId}
                    access={teamAccess(owner, permissionLevel)}
                    active={active && selected === key}
                  />
                )}
              </header>
              {key === "kpis" && (
                <FactoryProjectKpiValues
                  projectId={projectId}
                  embedded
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

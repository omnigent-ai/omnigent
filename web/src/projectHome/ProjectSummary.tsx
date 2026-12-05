import { useMemo, useState, type ReactElement, type ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  AlignLeftIcon,
  ChartNoAxesCombinedIcon,
  TargetIcon,
  UsersIcon,
  BotIcon,
  LightbulbIcon,
  ArrowDownIcon,
  ArrowUpIcon,
  HouseIcon,
  PencilIcon,
  SquareKanbanIcon,
  ScrollTextIcon,
  GitPullRequestArrowIcon,
  GitCommitHorizontalIcon,
  WalletIcon,
  CircleCheckIcon,
  type LucideIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  PROJECT_STATUS_WINDOWS,
  formatCents,
  formatLines,
  getProjectStatusSummary,
  projectStatusSummaryKey,
  sortStatusMembers,
  type ProjectStatusMember,
  type ProjectStatusSortKey,
  type ProjectStatusSummary,
  type ProjectStatusWindow,
} from "@/lib/projectStatusApi";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { SummarySectionHeader } from "./SummarySectionHeader";
import { SectionNavLayout, useSelectedSection, type SectionNavItem } from "./SectionNav";
import { ProjectDescriptionDialog } from "./ProjectDescriptionDialog";
import { MemberName, memberDisplayName } from "./MemberName";
import { ProjectInsightsSection } from "./ProjectInsights";
import { ProjectTrends } from "./ProjectTrends";
import { ProjectKpiTiles } from "./ProjectKpis";
import { useProjectIdentities } from "./useProjectIdentities";
import { ProjectStatusItemsDialog, type StatusDrilldown } from "./ProjectStatusItems";
import { useProjectMandate } from "./ProjectMandateDialog";
import { type ProjectHomeView, projectRulesPath } from "./projectHomeNavigation";
import { TicketLoadError } from "./TicketControls";
import { TicketMarkdown } from "./ticketImages";
import { ProjectMilestoneNote } from "./ProjectMilestoneNote";
import { useTicketProject } from "./useProjectTickets";

type SummarySection = "about" | "status" | "kpis" | "agents" | "people" | "insights";
const SUMMARY_SECTIONS: SectionNavItem<SummarySection>[] = [
  { key: "status", label: "Highlights", icon: ChartNoAxesCombinedIcon },
  { key: "kpis", label: "KPIs", icon: TargetIcon },
  { key: "insights", label: "Insights", icon: LightbulbIcon, dividerAfter: true },
  { key: "agents", label: "Agents", icon: BotIcon },
  { key: "people", label: "Tickets created", icon: UsersIcon },
  { key: "about", label: "About this project", icon: AlignLeftIcon },
];

/** The project's Summary tab: its charter, headline numbers, KPIs and per-member table. */
export function ProjectSummary({ projectName }: { projectName: string }) {
  const { projectId, projects } = useTicketProject(projectName);
  const selected = useSelectedSection(SUMMARY_SECTIONS.map((item) => item.key));
  const [statusWindow, setStatusWindow] = useState<ProjectStatusWindow>("7d");
  const [drilldown, setDrilldown] = useState<StatusDrilldown | null>(null);
  const summary = useQuery({
    queryKey: projectStatusSummaryKey(projectId, statusWindow),
    queryFn: ({ signal }) => getProjectStatusSummary(projectId as string, statusWindow, signal),
    enabled: projectId !== null,
    staleTime: 30_000,
  });
  const projectRow = useProjectMandate(projectId);
  const memberNames = useMemo(
    () =>
      new Map(
        (summary.data?.members ?? []).map((member) => [member.key, memberDisplayName(member)]),
      ),
    [summary.data],
  );
  if (projects.isLoading) return <Spinner aria-label="Loading project" />;
  if (projectId === null)
    return (
      <div className="mx-auto w-full max-w-6xl px-1 pt-3">
        <TicketLoadError error={projects.error ?? new Error("Project not found.")} />
      </div>
    );
  return (
    <div
      className="mx-auto flex min-h-0 w-full max-w-6xl flex-1 flex-col overflow-hidden px-1 pt-6 max-sm:px-4"
      data-testid="project-summary"
    >
      <ProjectMilestoneNote projectId={projectId} />
      <SectionNavLayout
        label="Summary sections"
        items={SUMMARY_SECTIONS}
        selected={selected}
        testId="project-summary-nav"
      >
        {selected === "about" && (
          <ProjectCharter projectName={projectName} projectId={projectId} summary={summary.data} />
        )}
        {selected === "status" && (
          <section aria-label="Headline numbers" className="@container/scorecards">
            <SummarySectionHeader
              title="Highlights"
              about="Project activity and results over the selected time period."
              actions={
                <>
                  {summary.data && (
                    <span className="text-sm text-muted-foreground">
                      {summary.data.since_day_utc
                        ? `${new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" }).formatRange(new Date(`${summary.data.since_day_utc}T00:00:00Z`), new Date(`${summary.data.today_utc}T00:00:00Z`))} · UTC`
                        : `All time through ${new Intl.DateTimeFormat("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" }).format(new Date(`${summary.data.today_utc}T00:00:00Z`))} · UTC`}
                    </span>
                  )}
                  <WindowPicker value={statusWindow} onChange={setStatusWindow} />
                </>
              }
            />
            <TicketLoadError
              error={summary.error}
              hasData={summary.data !== undefined}
              onRetry={() => void summary.refetch()}
            />
            {summary.data ? (
              <>
                <HeadlineNumbers summary={summary.data} onDrill={setDrilldown} />
                <hr className="mb-6 border-border/60" />
                <ProjectTrends
                  projectId={projectId}
                  statusWindow={statusWindow}
                  onDrill={setDrilldown}
                />
              </>
            ) : summary.isPending ? (
              <Spinner aria-label="Loading summary" />
            ) : null}
          </section>
        )}
        {selected === "kpis" && (
          <div className="space-y-8">
            <ProjectKpiTiles projectId={projectId} onDrill={setDrilldown} />
            <RoleKpis projectId={projectId} />
          </div>
        )}
        {selected === "agents" && (
          <section aria-label="Agents">
            <SummarySectionHeader
              title="Agents"
              about="The work agents did and what it cost. People's own chats count here too, since that is where their spend comes from."
              actions={<WindowPicker value={statusWindow} onChange={setStatusWindow} />}
            />
            {summary.data ? (
              <AgentsTable
                summary={summary.data}
                statusWindow={statusWindow}
                onDrill={setDrilldown}
              />
            ) : summary.isPending ? (
              <Spinner aria-label="Loading agents" />
            ) : (
              <p className="text-sm text-muted-foreground">Agents are unavailable right now.</p>
            )}
          </section>
        )}
        {selected === "people" && (
          <section aria-label="Tickets created">
            <SummarySectionHeader
              title="Tickets created"
              about="Tickets each person asked for, including ones an agent filed for them."
              actions={<WindowPicker value={statusWindow} onChange={setStatusWindow} />}
            />
            {summary.data ? (
              <PeopleTable
                members={summary.data.members}
                statusWindow={statusWindow}
                onDrill={setDrilldown}
              />
            ) : summary.isPending ? (
              <Spinner aria-label="Loading people" />
            ) : (
              <p className="text-sm text-muted-foreground">People are unavailable right now.</p>
            )}
          </section>
        )}
        {selected === "insights" && (
          <ProjectInsightsSection
            projectId={projectId}
            statusWindow={statusWindow}
            isOwner={projectRow.data !== undefined && projectRow.data.shared !== true}
            headerActions={<WindowPicker value={statusWindow} onChange={setStatusWindow} />}
          />
        )}
      </SectionNavLayout>
      {drilldown && (
        <ProjectStatusItemsDialog
          projectId={projectId}
          projectName={projectName}
          drilldown={drilldown}
          memberNames={memberNames}
          onClose={() => setDrilldown(null)}
        />
      )}
    </div>
  );
}

function ProjectCharter({
  projectName,
  projectId,
  summary,
}: {
  projectName: string;
  projectId: string;
  summary: ProjectStatusSummary | undefined;
}) {
  const info = useServerInfo();
  const project = useProjectMandate(projectId);
  const [editing, setEditing] = useState(false);
  const descriptionEnabled = info !== "loading" && info.project_description === true;
  // Members read it; the owner edits it here, and the Lead through its tool.
  const canEdit = descriptionEnabled && project.data !== undefined && project.data.shared !== true;
  const description = (project.data?.description ?? summary?.description ?? "").trim();
  return (
    <section aria-label="Description">
      <SummarySectionHeader
        title="About this project"
        actions={
          <>
            <Button asChild variant="outline" size="sm" data-testid="project-summary-rules-link">
              <Link to={projectRulesPath(projectId)}>
                <ScrollTextIcon aria-hidden />
                How this project works
              </Link>
            </Button>
            {canEdit && (
              <Button variant="outline" size="sm" onClick={() => setEditing(true)}>
                <PencilIcon aria-hidden />
                {description ? "Edit" : "Add description"}
              </Button>
            )}
          </>
        }
      />
      {project.isPending && !summary ? (
        <Spinner aria-label="Loading description" />
      ) : description ? (
        <TicketMarkdown className="text-ui leading-relaxed">{description}</TicketMarkdown>
      ) : (
        <p className="text-sm text-muted-foreground">
          {canEdit
            ? "No description yet. Add one so the team knows what this project is for."
            : "No description yet."}
        </p>
      )}
      {editing && (
        <ProjectDescriptionDialog projectName={projectName} onClose={() => setEditing(false)} />
      )}
    </section>
  );
}

export function WindowPicker({
  value,
  onChange,
}: {
  value: ProjectStatusWindow;
  onChange: (statusWindow: ProjectStatusWindow) => void;
}) {
  return (
    <div role="group" aria-label="Time window" className="flex rounded-md border p-0.5">
      {PROJECT_STATUS_WINDOWS.map((option) => (
        <Button
          key={option.id}
          variant="ghost"
          size="sm"
          aria-pressed={value === option.id}
          className={cn("h-7 px-2.5", value === option.id && "bg-muted font-medium")}
          onClick={() => onChange(option.id)}
        >
          {option.label}
        </Button>
      ))}
    </div>
  );
}

function HeadlineNumbers({
  summary,
  onDrill,
}: {
  summary: ProjectStatusSummary;
  onDrill: (drilldown: StatusDrilldown) => void;
}) {
  const { totals, sources, window: range } = summary;
  return (
    <dl
      data-testid="status-numbers"
      className={cn(
        "mb-6 grid grid-cols-1 gap-4 @min-[24rem]/scorecards:grid-cols-2",
        totals.changes_landed != null
          ? "@min-[48rem]/scorecards:grid-cols-3 @min-[60rem]/scorecards:grid-cols-5"
          : "@min-[48rem]/scorecards:grid-cols-4",
      )}
    >
      <StatTile
        icon={GitPullRequestArrowIcon}
        label="PRs merged"
        value={totals.prs_merged === null ? "—" : String(totals.prs_merged)}
        onOpen={
          totals.prs_merged === null
            ? undefined
            : () => onDrill({ label: "PRs merged", metric: "merged_prs", range })
        }
      />
      {totals.changes_landed != null && (
        <StatTile
          icon={GitCommitHorizontalIcon}
          label="Changes landed"
          value={String(totals.changes_landed)}
          note={landedLinesNote(totals)}
          onOpen={() => onDrill({ label: "Changes landed", metric: "changes_landed", range })}
        />
      )}
      <StatTile
        icon={WalletIcon}
        label="Spent"
        value={formatCents(totals.spend_cents)}
        note={sources.spend === "unavailable" ? "Not tracked on this server" : undefined}
        onOpen={
          totals.spend_cents === null
            ? undefined
            : () => onDrill({ label: "Spent", metric: "spend_usd", range })
        }
      />
      <StatTile icon={UsersIcon} label="Team" value={<TeamValue members={summary.members} />} />
      <StatTile
        icon={CircleCheckIcon}
        label="Tickets done"
        value={String(totals.tickets_done)}
        onOpen={() => onDrill({ label: "Tickets done", metric: "tickets_shipped", range })}
      />
    </dl>
  );
}

/** People and team members (the Lead and named roles; the agents pool doesn't count). */
function teamParts(members: readonly ProjectStatusMember[]) {
  const people = members.filter((member) => member.kind === "human").length;
  const roles = members.filter((member) => member.kind === "identity").length;
  return [
    { count: people, noun: people === 1 ? "person" : "people", narrowDrops: "" },
    { count: roles, noun: roles === 1 ? "team member" : "team members", narrowDrops: "team " },
  ];
}

/** "2 people · 10 team members". */
export function teamCount(members: readonly ProjectStatusMember[]): string {
  return teamParts(members)
    .map((part) => `${part.count} ${part.noun}`)
    .join(" · ");
}

/** The team tile's value: stacked counts with smaller labels. */
function TeamValue({ members }: { members: readonly ProjectStatusMember[] }) {
  const words = "text-sm font-medium text-muted-foreground";
  return (
    <span data-testid="team-value" className="flex flex-col items-start gap-1">
      {teamParts(members).map((part) => (
        <span key={part.noun}>
          {part.count}
          <span className={words}>
            {" "}
            {part.narrowDrops ? (
              <>
                {/* Read in full, shown only when the tile has room for it. */}
                <span className="@max-[16rem]/tile:sr-only">{part.narrowDrops}</span>
                {part.noun.slice(part.narrowDrops.length)}
              </>
            ) : (
              part.noun
            )}
          </span>
        </span>
      ))}
    </span>
  );
}

function StatTile({
  icon: Icon,
  label,
  value,
  note,
  onOpen,
}: {
  icon: LucideIcon;
  label: string;
  value: ReactNode;
  note?: string;
  onOpen?: () => void;
}) {
  return (
    <div
      className={cn(
        "@container/tile flex min-h-50 min-w-0 flex-col rounded-[16px] border border-border/60 bg-background p-3 shadow-sm transition-colors",
        onOpen && "hover:border-border",
      )}
    >
      <dt className="flex flex-col items-start gap-2 text-sm font-medium text-muted-foreground">
        <span className="flex size-10 items-center justify-center rounded-xl bg-primary/5 text-primary">
          <Icon aria-hidden className="size-5" />
        </span>
        {label}
      </dt>
      {note && <dd className="mt-3 text-sm leading-relaxed text-muted-foreground">{note}</dd>}
      <dd className="mt-auto self-start pt-6 text-left text-3xl font-semibold tracking-tight tabular-nums">
        {onOpen ? (
          <button
            type="button"
            className="rounded-sm underline-offset-4 hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
            aria-label={`${label}${typeof value === "string" ? `: ${value}` : ""}. Show the items behind it`}
            onClick={onOpen}
          >
            {value}
          </button>
        ) : (
          value
        )}
      </dd>
    </div>
  );
}

const COLUMNS: { key: ProjectStatusSortKey; label: string; numeric: boolean }[] = [
  { key: "name", label: "Agent", numeric: false },
  { key: "tickets_done", label: "Tickets serviced", numeric: true },
  { key: "prs_merged", label: "PRs merged", numeric: true },
  { key: "lines_added", label: "Lines landed", numeric: true },
  { key: "spend_cents", label: "Spend", numeric: true },
  { key: "cost_per_merged_pr_cents", label: "Cost per merged PR", numeric: true },
];

/** "+120 / −30 lines", and how many commits that covers when some aren't counted yet. */
export function landedLinesNote(totals: ProjectStatusSummary["totals"]): string | undefined {
  const counted = totals.changes_landed_lines_counted ?? 0;
  if (!counted || totals.changes_landed == null) return undefined;
  const lines = `${formatLines(totals.changes_landed_lines_added, totals.changes_landed_lines_removed)} lines`;
  return counted < totals.changes_landed
    ? `${lines}, ${counted} of ${totals.changes_landed} counted`
    : lines;
}

/** Agent rows plus each person's own chats that did work: the rows spend and tickets come from. */
export function agentRows(members: readonly ProjectStatusMember[]): ProjectStatusMember[] {
  return members.filter(
    (member) =>
      member.kind !== "human" ||
      member.tickets_done > 0 ||
      (member.spend_cents ?? 0) > 0 ||
      (member.prs_merged ?? 0) > 0 ||
      (member.lines_added ?? 0) + (member.lines_removed ?? 0) > 0,
  );
}

function AgentsTable({
  summary,
  statusWindow,
  onDrill,
}: {
  summary: ProjectStatusSummary;
  statusWindow: ProjectStatusWindow;
  onDrill: (drilldown: StatusDrilldown) => void;
}) {
  const members = agentRows(summary.members);
  const { totals } = summary;
  const isMobile = useIsMobileViewport();
  const [sort, setSort] = useState<{ key: ProjectStatusSortKey; direction: "asc" | "desc" }>({
    key: "tickets_done",
    direction: "desc",
  });
  if (!members.length)
    return <p className="text-sm text-muted-foreground">No agents have activity yet.</p>;
  const rows = sortStatusMembers(members, sort.key, sort.direction);
  // Lines show once a host has counted any landed commit.
  const showLines = (totals.changes_landed_lines_counted ?? 0) > 0;
  if (isMobile)
    return (
      <AgentCards
        rows={rows}
        totals={totals}
        showLines={showLines}
        statusWindow={statusWindow}
        onDrill={onDrill}
      />
    );
  const columns = COLUMNS.filter((column) => column.key !== "lines_added" || showLines);
  return (
    <div className="overflow-x-auto rounded-lg border border-border/60">
      <table className="w-full text-sm">
        <thead className="border-b border-border/60 text-muted-foreground">
          <tr>
            {columns.map((column) => {
              const active = sort.key === column.key;
              return (
                <th
                  key={column.key}
                  scope="col"
                  aria-sort={
                    active ? (sort.direction === "asc" ? "ascending" : "descending") : undefined
                  }
                  className={cn(
                    "px-3 py-2 font-medium",
                    column.numeric ? "text-right" : "text-left",
                  )}
                >
                  <button
                    type="button"
                    className="inline-flex items-center gap-1 rounded-sm hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
                    onClick={() =>
                      setSort({
                        key: column.key,
                        direction:
                          active && sort.direction === "desc"
                            ? "asc"
                            : active
                              ? "desc"
                              : column.numeric
                                ? "desc"
                                : "asc",
                      })
                    }
                  >
                    {column.label}
                    {active &&
                      (sort.direction === "asc" ? (
                        <ArrowUpIcon aria-hidden className="size-3.5" />
                      ) : (
                        <ArrowDownIcon aria-hidden className="size-3.5" />
                      ))}
                  </button>
                </th>
              );
            })}
          </tr>
        </thead>
        <tbody className="divide-y divide-border/60">
          {rows.map((member) => (
            <tr key={member.key}>
              <th scope="row" className="px-3 py-2 text-left font-normal">
                <span className="flex items-center">
                  <MemberName member={member} />
                  {member.kind === "human" && (
                    <span className="shrink-0 text-muted-foreground">&rsquo;s own chats</span>
                  )}
                </span>
              </th>
              <NumberCell
                label={`Tickets serviced by ${memberDisplayName(member)}`}
                onOpen={() =>
                  onDrill({
                    label: "Tickets serviced",
                    metric: "tickets_shipped",
                    range: statusWindow,
                    member: member.key,
                  })
                }
              >
                {String(member.tickets_done)}
              </NumberCell>
              <NumberCell
                label={`PRs merged by ${memberDisplayName(member)}`}
                onOpen={
                  member.prs_merged === null
                    ? undefined
                    : () =>
                        onDrill({
                          label: "PRs merged",
                          metric: "merged_prs",
                          range: statusWindow,
                          member: member.key,
                        })
                }
              >
                {member.prs_merged === null ? "—" : String(member.prs_merged)}
              </NumberCell>
              {showLines && (
                <NumberCell label={`Lines landed for ${memberDisplayName(member)}`}>
                  {formatLines(member.lines_added, member.lines_removed)}
                </NumberCell>
              )}
              <NumberCell
                label={`Spend by ${memberDisplayName(member)}`}
                onOpen={
                  member.spend_cents === null
                    ? undefined
                    : () =>
                        onDrill({
                          label: "Spent",
                          metric: "spend_usd",
                          range: statusWindow,
                          member: member.key,
                        })
                }
              >
                {formatCents(member.spend_cents)}
              </NumberCell>
              <NumberCell>{formatCents(member.cost_per_merged_pr_cents)}</NumberCell>
            </tr>
          ))}
        </tbody>
        <tfoot className="border-t border-border/60 font-medium">
          <tr data-testid="agents-total">
            <th scope="row" className="px-3 py-2 text-left">
              Total
            </th>
            <NumberCell>{String(totals.tickets_done)}</NumberCell>
            <NumberCell>{totals.prs_merged === null ? "—" : String(totals.prs_merged)}</NumberCell>
            {showLines && (
              <NumberCell>
                {formatLines(
                  totals.changes_landed_lines_added,
                  totals.changes_landed_lines_removed,
                )}
              </NumberCell>
            )}
            <NumberCell>{formatCents(totals.spend_cents)}</NumberCell>
            <NumberCell>{formatCents(totals.cost_per_merged_pr_cents)}</NumberCell>
          </tr>
        </tfoot>
      </table>
    </div>
  );
}

function plural(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

/** One figure in an agent card's line; a figure with items behind it opens them. */
function CardFigure({
  children,
  label,
  onOpen,
}: {
  children: ReactNode;
  label?: string;
  onOpen?: () => void;
}) {
  if (!onOpen) return <span>{children}</span>;
  return (
    <button
      type="button"
      className="rounded-sm underline-offset-4 hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
      aria-label={label ? `${label}: show the items behind it` : undefined}
      onClick={onOpen}
    >
      {children}
    </button>
  );
}

/** A card's figures, separated by dots, wrapping between figures rather than inside one. */
function CardFigures({ children }: { children: (ReactElement | false)[] }) {
  // Drops the figures a card doesn't have; each keeps its own key.
  const shown = children.filter((figure): figure is ReactElement => figure !== false);
  return (
    <span className="mt-0.5 flex flex-wrap gap-x-1.5 text-xs text-muted-foreground tabular-nums">
      {shown.map((figure, index) => (
        <span key={figure.key} className="whitespace-nowrap">
          {index > 0 && <span aria-hidden="true">· </span>}
          {figure}
        </span>
      ))}
    </span>
  );
}

/**
 * On a phone, each agent as a short card: its name on its own line, then its figures,
 * so names aren't broken mid-word and nothing scrolls sideways. The totals come last.
 */
function AgentCards({
  rows,
  totals,
  showLines,
  statusWindow,
  onDrill,
}: {
  rows: ProjectStatusMember[];
  totals: ProjectStatusSummary["totals"];
  showLines: boolean;
  statusWindow: ProjectStatusWindow;
  onDrill: (drilldown: StatusDrilldown) => void;
}) {
  return (
    <ul
      className="divide-y divide-border/60 rounded-lg border border-border/60 text-sm"
      data-testid="agents-cards"
    >
      {rows.map((member) => {
        const name = memberDisplayName(member);
        return (
          <li key={member.key} className="px-3 py-2.5" data-testid="agent-card">
            <span className="flex min-w-0 items-center">
              <MemberName member={member} />
              {member.kind === "human" && (
                <span className="shrink-0 text-muted-foreground">&rsquo;s own chats</span>
              )}
            </span>
            <CardFigures>
              {[
                <CardFigure
                  key="tickets"
                  label={`Tickets serviced by ${name}`}
                  onOpen={() =>
                    onDrill({
                      label: "Tickets serviced",
                      metric: "tickets_shipped",
                      range: statusWindow,
                      member: member.key,
                    })
                  }
                >
                  {plural(member.tickets_done, "ticket", "tickets")}
                </CardFigure>,
                member.prs_merged !== null && (
                  <CardFigure
                    key="prs"
                    label={`PRs merged by ${name}`}
                    onOpen={() =>
                      onDrill({
                        label: "PRs merged",
                        metric: "merged_prs",
                        range: statusWindow,
                        member: member.key,
                      })
                    }
                  >
                    {plural(member.prs_merged, "PR merged", "PRs merged")}
                  </CardFigure>
                ),
                showLines && (
                  <CardFigure key="lines">
                    {formatLines(member.lines_added, member.lines_removed)} lines
                  </CardFigure>
                ),
                member.spend_cents !== null && (
                  <CardFigure
                    key="spend"
                    label={`Spend by ${name}`}
                    onOpen={() =>
                      onDrill({
                        label: "Spent",
                        metric: "spend_usd",
                        range: statusWindow,
                        member: member.key,
                      })
                    }
                  >
                    {formatCents(member.spend_cents)} spent
                  </CardFigure>
                ),
                member.cost_per_merged_pr_cents !== null && (
                  <CardFigure key="per-pr">
                    {formatCents(member.cost_per_merged_pr_cents)} per merged PR
                  </CardFigure>
                ),
              ]}
            </CardFigures>
          </li>
        );
      })}
      <li className="px-3 py-2.5 font-medium" data-testid="agents-total">
        Total
        <CardFigures>
          {[
            <span key="tickets">{plural(totals.tickets_done, "ticket", "tickets")}</span>,
            totals.prs_merged !== null && (
              <span key="prs">{plural(totals.prs_merged, "PR merged", "PRs merged")}</span>
            ),
            showLines && (
              <span key="lines">
                {formatLines(
                  totals.changes_landed_lines_added,
                  totals.changes_landed_lines_removed,
                )}{" "}
                lines
              </span>
            ),
            totals.spend_cents !== null && (
              <span key="spend">{formatCents(totals.spend_cents)} spent</span>
            ),
          ]}
        </CardFigures>
      </li>
    </ul>
  );
}

/** Everyone on the project with the tickets they asked for, most first. */
function PeopleTable({
  members,
  statusWindow,
  onDrill,
}: {
  members: ProjectStatusMember[];
  statusWindow: ProjectStatusWindow;
  onDrill: (drilldown: StatusDrilldown) => void;
}) {
  const people = members
    .filter((member) => member.kind === "human")
    .sort(
      (left, right) =>
        (right.tickets_submitted ?? 0) - (left.tickets_submitted ?? 0) ||
        memberDisplayName(left).localeCompare(memberDisplayName(right)),
    );
  if (!people.length) return <p className="text-sm text-muted-foreground">No people yet.</p>;
  return (
    <div className="overflow-x-auto rounded-lg border border-border/60">
      <table className="w-full text-sm">
        <thead className="border-b border-border/60 text-muted-foreground">
          <tr>
            <th scope="col" className="px-3 py-2 text-left font-medium">
              Person
            </th>
            <th scope="col" className="px-3 py-2 text-right font-medium">
              Tickets submitted
            </th>
          </tr>
        </thead>
        <tbody className="divide-y divide-border/60">
          {people.map((person) => (
            <tr key={person.key}>
              <th scope="row" className="px-3 py-2 text-left font-normal">
                <MemberName member={person} />
              </th>
              <NumberCell
                label={`Tickets submitted by ${memberDisplayName(person)}`}
                onOpen={() =>
                  onDrill({
                    label: "Tickets submitted",
                    metric: "tickets_submitted",
                    range: statusWindow,
                    member: person.key,
                  })
                }
              >
                {String(person.tickets_submitted ?? 0)}
              </NumberCell>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

function NumberCell({
  children,
  label,
  onOpen,
}: {
  children: ReactNode;
  label?: string;
  onOpen?: () => void;
}) {
  return (
    <td className="px-3 py-2 text-right tabular-nums">
      {onOpen ? (
        <button
          type="button"
          className="rounded-sm underline-offset-4 hover:underline focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
          aria-label={label ? `${label}: show the items behind it` : undefined}
          onClick={onOpen}
        >
          {children}
        </button>
      ) : (
        children
      )}
    </td>
  );
}

/**
 * The project's view toolbar, in the same place on every view: the Board /
 * Summary switch, an optional control after it (the board's ticket
 * filter) and optional tools at the right end.
 */
export function ProjectHomeTabs({
  view,
  onChange,
  className,
  trailing,
  end,
  showHome = false,
  rulesBadge = 0,
}: {
  view: ProjectHomeView;
  onChange: (view: ProjectHomeView) => void;
  className?: string;
  trailing?: ReactNode;
  end?: ReactNode;
  /** The project has a Home page, which comes first. */
  showHome?: boolean;
  rulesBadge?: number;
}) {
  return (
    <div
      className={cn(
        // Named like the top bar so tools moved here collapse at the same widths.
        // Labels give way to icons as the row narrows (see the tools' `@max-*/topbar` widths);
        // anything still too wide wraps to a second line instead of scrolling out of reach.
        "@container/topbar mx-4 flex shrink-0 flex-wrap items-center gap-x-3 gap-y-2.5 border-y border-border/70 py-2.5",
        className,
      )}
    >
      <div
        role="tablist"
        aria-label="Project views"
        className="flex shrink-0 rounded-[9px] bg-muted p-0.5"
      >
        {(
          [
            ...(showHome ? [{ id: "home", label: "Home", Icon: HouseIcon } as const] : []),
            { id: "board", label: "Board", Icon: SquareKanbanIcon },
            { id: "summary", label: "Summary", Icon: AlignLeftIcon },
            { id: "rules", label: "Rules", Icon: ScrollTextIcon },
          ] as const
        ).map(({ id, label, Icon }) => {
          const selected = view === id;
          return (
            <button
              key={id}
              type="button"
              role="tab"
              aria-selected={selected}
              aria-label={
                id === "rules" && rulesBadge > 0
                  ? `Rules, ${rulesBadge} proposed mandate changes`
                  : undefined
              }
              className={cn(
                "inline-flex h-7 items-center gap-1.5 rounded-[7px] px-2.5 text-[13px] font-medium whitespace-nowrap transition-colors focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none",
                selected
                  ? "bg-background text-foreground shadow-xs dark:bg-white/12"
                  : "text-muted-foreground hover:text-foreground",
              )}
              onClick={() => onChange(id)}
            >
              {/* Narrow rows and phones drop the icons so the tools keep their room. */}
              <Icon aria-hidden className="size-3.5 @max-[62rem]/topbar:hidden max-sm:hidden" />
              <span className="text-optical">{label}</span>
              {id === "rules" && rulesBadge > 0 && (
                <span
                  aria-hidden
                  data-testid="project-rules-tab-badge"
                  className="size-2 rounded-full bg-brand-accent"
                />
              )}
            </button>
          );
        })}
      </div>
      {trailing && (
        <div className="flex shrink-0 items-center max-sm:order-last max-sm:basis-full">
          {trailing}
        </div>
      )}
      {end && <div className="ml-auto flex min-w-0 items-center gap-1">{end}</div>}
    </div>
  );
}

/** Each role's own KPIs, by role; roles without KPIs are left out. */
function RoleKpis({ projectId }: { projectId: string }) {
  const identities = useProjectIdentities(projectId);
  const roles = (identities.data ?? []).filter((identity) => !identity.builtin);
  if (roles.length === 0) return null;
  return (
    <div className="space-y-6" data-testid="project-role-kpis">
      {roles.map((role) => (
        <ProjectKpiTiles
          key={role.id}
          projectId={projectId}
          identityId={role.id}
          title={`${role.name} KPIs`}
          hideWhenEmpty
        />
      ))}
    </div>
  );
}

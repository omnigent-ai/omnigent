import { SummarySectionHeader } from "./SummarySectionHeader";
import type { ReactNode } from "react";
import { useQuery } from "@tanstack/react-query";
import {
  InfoIcon,
  MessageSquareIcon,
  BotIcon,
  UsersIcon,
  RocketIcon,
  type LucideIcon,
} from "lucide-react";
import { Button } from "@/components/ui/button";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { Link } from "@/lib/routing";
import { cn } from "@/lib/utils";
import {
  formatTelemetryNumber,
  getProjectTelemetry,
  projectTelemetryKey,
  type ProjectTelemetry,
  type TelemetryPerson,
} from "@/lib/projectTelemetryApi";
import { prsMergedZeroNote, type ProjectStatusWindow } from "@/lib/projectStatusApi";
import { MemberName } from "./MemberName";
import { TicketLoadError } from "./TicketControls";

/** Numbers an insights panel shows; each panel answers one product question. */
export interface InsightsNumbers {
  workStart: ProjectTelemetry["work_start"];
  roles: ProjectTelemetry["role_interaction"];
  team: ProjectTelemetry["team_building"];
  shipping: ProjectTelemetry["throughput"];
}

export function insightsNumbers(telemetry: ProjectTelemetry): InsightsNumbers {
  return {
    workStart: telemetry.work_start,
    roles: telemetry.role_interaction,
    team: telemetry.team_building,
    shipping: telemetry.throughput,
  };
}

function About({ label, children }: { label: string; children: ReactNode }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <button
          type="button"
          aria-label={label}
          className="-m-1 inline-flex size-6 items-center justify-center rounded-full text-muted-foreground hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring focus-visible:outline-none"
        >
          <InfoIcon className="size-4" />
        </button>
      </TooltipTrigger>
      <TooltipContent className="max-w-64">{children}</TooltipContent>
    </Tooltip>
  );
}

// Each metric keeps its label above its bottom-aligned value.
const CELL = "flex min-h-28 min-w-0 flex-col gap-3 rounded-xl bg-muted/20 p-3";

/**
 * One panel: a title, its question behind an info button, then a two-column grid of
 * cells. A share bar takes a full row, and a lone last number widens to fill its row,
 * so a panel has exactly the cells its numbers need and none sit empty.
 */
function Panel({
  icon: Icon,
  title,
  about,
  bar,
  stats,
}: {
  title: string;
  icon: LucideIcon;
  /** The question the panel answers and the decision it informs. */
  about: string;
  bar?: ReactNode;
  /** The panel's numbers in order; a missing one (`null`) takes no cell. */
  stats: (StatProps | null)[];
}) {
  const shown = stats.filter((stat): stat is StatProps => stat !== null);
  return (
    <section
      aria-label={title}
      className="flex flex-col overflow-hidden rounded-[16px] border border-border/60 bg-background shadow-sm"
      data-testid="insights-panel"
    >
      <div className="flex items-center gap-2 p-3">
        <span className="flex size-9 shrink-0 items-center justify-center rounded-xl bg-primary/5 text-primary">
          <Icon aria-hidden className="size-4" />
        </span>
        <h3 className="text-sm font-medium">{title}</h3>
        <About label={`About ${title}`}>{about}</About>
      </div>
      <dl
        className="grid flex-1 auto-rows-fr grid-cols-2 gap-3 px-3 pb-3"
        data-testid="insights-grid"
      >
        {bar && (
          <div className={cn(CELL, "order-last col-span-2")} data-testid="insights-cell">
            <dt className="text-sm text-muted-foreground">
              {title === "Starting work" ? "Work entry points" : "How roles were created"}
            </dt>
            <dd className="mt-auto">{bar}</dd>
          </div>
        )}
        {shown.map((stat, index) => (
          <Stat
            key={stat.label}
            {...stat}
            primary={index === 0}
            wide={shown.length % 2 === 1 && index === shown.length - 1}
          />
        ))}
      </dl>
    </section>
  );
}

interface StatProps {
  value: string;
  label: string;
  /** Tint the number when it signals a problem, e.g. stalled work. */
  warn?: boolean;
  /** A caveat about this number, shown behind an info button. */
  note?: string;
}

/** A metric with its label above the bottom-aligned number. */
function Stat({
  value,
  label,
  warn = false,
  note,
  wide = false,
  primary = false,
}: StatProps & {
  /** Spans both columns: the panel's lone last number. */
  wide?: boolean;
  primary?: boolean;
}) {
  return (
    <div className={cn(CELL, wide && "col-span-2")} data-testid="insights-cell">
      <dt className="text-sm break-words text-muted-foreground">{label}</dt>
      <dd
        className={cn(
          "mt-auto flex items-center gap-1 leading-tight tabular-nums",
          primary
            ? "text-3xl font-semibold tracking-tight"
            : "text-lg font-medium text-muted-foreground",
          warn && "text-warning",
        )}
      >
        {value}
        {note && <About label={`About ${label}`}>{note}</About>}
      </dd>
    </div>
  );
}

/** A share bar with a dot legend, e.g. roles created by the Lead vs by hand. */
function ShareBar({ parts }: { parts: { label: string; value: number; className: string }[] }) {
  const total = parts.reduce((sum, part) => sum + part.value, 0);
  // Nothing to split yet: an empty track keeps the row, so the grid doesn't shift.
  if (total === 0)
    return (
      <div className="space-y-1.5">
        <div className="h-2 rounded-full bg-muted" aria-hidden />
        <p className="text-sm text-muted-foreground">No data yet</p>
      </div>
    );
  return (
    <div className="space-y-1.5">
      <div className="flex h-2 overflow-hidden rounded-full bg-muted" aria-hidden>
        {parts.map((part) => (
          <span
            key={part.label}
            className={part.className}
            style={{ width: `${(part.value / total) * 100}%` }}
          />
        ))}
      </div>
      <p className="flex flex-wrap gap-x-3 gap-y-0.5 text-sm text-muted-foreground">
        {parts.map((part) => (
          <span key={part.label} className="inline-flex items-center gap-1.5">
            <span aria-hidden className={cn("size-2 rounded-full", part.className)} />
            {`${part.label} ${Math.round((part.value / total) * 100)}%`}
          </span>
        ))}
      </p>
    </div>
  );
}

const NOT_MEASURED =
  "Stored messages can't tell a person's words from the server's own notices. These numbers appear once the usage log records each message as it's sent.";

/** The question-led panels shared by a project's Summary and the Insights page. */
export function InsightsPanels({ numbers }: { numbers: InsightsNumbers }) {
  const { workStart, roles, team, shipping } = numbers;
  const unmeasured = roles.messages_to_lead === null;
  return (
    <TooltipProvider delayDuration={200}>
      <div className="space-y-2">
        <div className="@container">
          <div className="grid grid-cols-1 items-stretch gap-4 @xl:grid-cols-2">
            <Panel
              icon={MessageSquareIcon}
              title="Starting work"
              about="Is chat or the board the real front door? This decides what the project page leads with."
              bar={
                <ShareBar
                  parts={[
                    {
                      label: "Chat",
                      value: workStart.people.session_first,
                      className: "bg-primary",
                    },
                    {
                      label: "Tickets",
                      value: workStart.people.ticket_first,
                      className: "bg-primary/40",
                    },
                    {
                      label: "Both",
                      value: workStart.people.both,
                      className: "bg-muted-foreground/50",
                    },
                  ]}
                />
              }
              stats={[
                {
                  value: formatTelemetryNumber(workStart.sessions_started_by_people),
                  label: "Sessions by people",
                },
                {
                  value: formatTelemetryNumber(workStart.tickets_filed_directly),
                  label: "Board tickets",
                },
                {
                  value: formatTelemetryNumber(workStart.tickets_filed_from_a_chat),
                  label: "Chat tickets",
                },
                {
                  value: formatTelemetryNumber(workStart.tickets_filed_by_agents),
                  label: "Agent tickets",
                },
              ]}
            />
            <Panel
              icon={BotIcon}
              title="Lead and roles"
              about="Do people talk to roles, or route everything through tickets? This decides whether roles get their own chat entry points."
              stats={[
                { value: formatTelemetryNumber(roles.messages_to_lead), label: "Messages to Lead" },
                {
                  value: formatTelemetryNumber(roles.messages_to_roles),
                  label: "Messages to roles",
                },
                {
                  value: formatTelemetryNumber(roles.people_messaging_roles),
                  label: "People messaging roles",
                },
                {
                  value: formatTelemetryNumber(roles.people_ticket_only),
                  label: "Comment-only people",
                },
                { value: formatTelemetryNumber(roles.side_chats_opened), label: "Side chats" },
              ]}
            />
            <Panel
              icon={UsersIcon}
              title="Team"
              about="Do people trust the Lead to staff the project? If roles keep being reworked, invest in better role defaults."
              bar={
                <ShareBar
                  parts={[
                    {
                      label: "By the Lead",
                      value: team.roles_created_by_lead,
                      className: "bg-primary",
                    },
                    {
                      label: "By hand",
                      value: team.roles_created_by_hand,
                      className: "bg-muted-foreground/50",
                    },
                  ]}
                />
              }
              stats={[
                { value: formatTelemetryNumber(team.roles), label: "Roles" },
                {
                  value: formatTelemetryNumber(team.roles_edited_after_creation),
                  label: "Edited after creation",
                },
                {
                  value: formatTelemetryNumber(team.median_hours_to_last_role_edit, " h"),
                  label: "Median to last edit",
                },
              ]}
            />
            <Panel
              icon={RocketIcon}
              title="Shipping"
              about="Is the factory productive, and where does work get stuck? This points performance and workflow fixes."
              stats={[
                {
                  value: formatTelemetryNumber(shipping.tickets_shipped),
                  label: "Tickets shipped",
                },
                {
                  value: formatTelemetryNumber(shipping.merged_prs),
                  label: "PRs merged",
                  note: prsMergedZeroNote(shipping.merged_prs, shipping.tickets_shipped),
                },
                shipping.changes_landed != null
                  ? {
                      value: formatTelemetryNumber(shipping.changes_landed),
                      label: "Changes landed",
                    }
                  : null,
                shipping.daily_active_humans != null
                  ? {
                      value: formatTelemetryNumber(shipping.daily_active_humans),
                      label: "Daily active people (weekdays)",
                    }
                  : null,
                shipping.spend_per_finished_ticket_usd != null
                  ? {
                      value: `$${shipping.spend_per_finished_ticket_usd.toFixed(2)}`,
                      label: "Spend per shipped ticket",
                    }
                  : null,
                {
                  value: formatTelemetryNumber(shipping.time_to_merged_median_hours, " h"),
                  label: "Median time to ship",
                },
                {
                  value: formatTelemetryNumber(shipping.review_rounds_per_shipped_ticket),
                  label: "Review rounds per ticket",
                },
                {
                  value: formatTelemetryNumber(shipping.stalled_tickets),
                  label: "Stalled 3+ days",
                  warn: (shipping.stalled_tickets ?? 0) > 0,
                },
              ]}
            />
          </div>
        </div>
        {unmeasured && (
          <p className="flex items-center gap-1.5 text-sm text-muted-foreground">
            Messages aren't measured yet.
            <About label="Why messages aren't measured">{NOT_MEASURED}</About>
          </p>
        )}
      </div>
    </TooltipProvider>
  );
}

const PEOPLE_COLUMNS: { key: keyof TelemetryPerson; label: string }[] = [
  { key: "sessions_started", label: "Sessions" },
  { key: "tickets_filed", label: "Tickets filed" },
  { key: "messages_to_lead", label: "To the Lead" },
  { key: "messages_to_roles", label: "To roles" },
  { key: "side_chats_opened", label: "Side chats" },
  { key: "ticket_comments", label: "Comments" },
];

// On narrow screens the table scrolls sideways; names stay on one line and pinned.
const PERSON_CELL = "sticky left-0 z-10 bg-background px-3 py-2 text-left whitespace-nowrap";

export function InsightsPeopleTable({ people }: { people: TelemetryPerson[] }) {
  if (!people.length)
    return <p className="text-sm text-muted-foreground">No activity from people yet.</p>;
  return (
    <div className="overflow-x-auto rounded-[16px] border border-border/60 bg-background">
      <table className="w-full text-sm">
        <thead className="border-b border-border/60 text-muted-foreground">
          <tr>
            <th scope="col" className={cn(PERSON_CELL, "font-medium")}>
              Person
            </th>
            {PEOPLE_COLUMNS.map((column) => (
              <th
                key={column.key}
                scope="col"
                className="px-3 py-2 text-right font-medium whitespace-nowrap"
              >
                {column.label}
              </th>
            ))}
          </tr>
        </thead>
        <tbody className="divide-y divide-border/60">
          {people.map((person) => (
            <tr key={person.user_id}>
              <th scope="row" className={cn(PERSON_CELL, "font-normal")}>
                <MemberName
                  member={{ kind: "human", name: person.user_id, user_id: person.user_id }}
                />
              </th>
              {PEOPLE_COLUMNS.map((column) => (
                <td key={column.key} className="px-3 py-2 text-right tabular-nums">
                  {formatTelemetryNumber(person[column.key] as number | null)}
                </td>
              ))}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  );
}

/** The Summary's Insights section for one project, over the Summary's window. */
export function ProjectInsightsSection({
  projectId,
  statusWindow,
  isOwner,
  headerActions,
}: {
  projectId: string;
  statusWindow: ProjectStatusWindow;
  isOwner: boolean;
  headerActions?: ReactNode;
}) {
  const telemetry = useQuery({
    queryKey: projectTelemetryKey(projectId, statusWindow),
    queryFn: ({ signal }) => getProjectTelemetry(projectId, statusWindow, signal),
    staleTime: 60_000,
  });
  return (
    <section aria-label="Insights" data-testid="project-insights">
      <SummarySectionHeader
        title="Insights"
        about="How people and agents use this project, and what gets shipped."
        actions={
          <>
            {headerActions}
            {isOwner && (
              <Button variant="outline" size="sm" asChild>
                <Link to="/insights">All your projects</Link>
              </Button>
            )}
          </>
        }
      />
      <TicketLoadError
        error={telemetry.error}
        hasData={telemetry.data !== undefined}
        onRetry={() => void telemetry.refetch()}
      />
      {telemetry.data ? (
        <>
          <InsightsPanels numbers={insightsNumbers(telemetry.data)} />
          {telemetry.data.people && (
            <div className="mt-6 space-y-3 border-t border-border/60 pt-6">
              <h3 className="text-sm font-medium">{isOwner ? "By person" : "Your activity"}</h3>
              <InsightsPeopleTable people={telemetry.data.people} />
            </div>
          )}
        </>
      ) : (
        !telemetry.error && <Spinner aria-label="Loading insights" />
      )}
    </section>
  );
}

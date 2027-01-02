import { factoryIdentitiesOptions } from "@/lib/factoryIdentityQueries";
// The "team is ready" card a Lead's `factory-team` block renders as. The block names roles by
// id; their names, avatars, harnesses and state come from the project's current team.
import { useQueries, useQuery } from "@tanstack/react-query";
import { ChevronRightIcon, UsersIcon, XIcon } from "lucide-react";
import { useId, type ReactNode } from "react";
import { harnessDisplayName } from "@/lib/agentLabels";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { Button } from "@/components/ui/button";
import { sessionQueryOptions } from "@/hooks/useSession";
import type { ProjectIdentity } from "@/lib/factoryApi";
import type { TeamFence } from "@/lib/factoryFences";
import { Link } from "@/lib/routing";
import { getSessionSlim } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";
import { FactoryAvatar } from "@/projectHome/FactoryAvatar";
import { agentTeamsSearch } from "@/projectHome/FactoryProjectRules";
import { teamAccess } from "@/projectHome/FactoryTeamDialog";
import {
  PROJECT_ID_PARAM,
  projectHomePath,
  teamEditorReturnState,
} from "@/projectHome/projectHomeNavigation";
import { TOOL_SURFACE_WIDTH_CLASS } from "./toolSurface";
import { useFenceCardProject } from "./useFenceCardProject";

export const DEFAULT_TEAM_TITLE = "Your team is ready";

/** The session's project as the card needs it; `canManage` lets each row edit its role. */
export interface FactoryTeamCardProject {
  projectId: string;
  projectName: string;
  canManage: boolean;
  /** The session of the chat that shows the card, which the team editor's Back returns to. */
  chatSessionId?: string | null;
}

interface Row {
  identity: ProjectIdentity;
  summary: string;
}

function projectLink(project: FactoryTeamCardProject, search: (base: URLSearchParams) => string) {
  const base = new URLSearchParams({ [PROJECT_ID_PARAM]: project.projectId });
  return `${projectHomePath(project.projectName)}?${search(base)}`;
}

/**
 * The team card for a `factory-team` block in the shown role session's reply. With Factory
 * off, or outside a role's session, `useFenceCardProject` reads nothing and it stays code.
 */
export function FactoryTeamCard({
  fence,
  fallback,
  onUnpin,
}: {
  fence: TeamFence;
  fallback: ReactNode;
  /** Unpins the card from above the composer; only a pinned card has it. */
  onUnpin?: () => void;
}) {
  const project = teamCardProject(useFenceCardProject());
  return (
    <FactoryTeamCardView fence={fence} project={project} fallback={fallback} onUnpin={onUnpin} />
  );
}

/** The project a team card shows in, or `null` when it shows its block as code. */
export function teamCardProject(
  project: ReturnType<typeof useFenceCardProject>,
): FactoryTeamCardProject | null | "loading" {
  if (project.loading) return "loading";
  const settings = project.settings.data;
  // Rows open the Rules view's team editor, which only beta projects have.
  return project.projectId !== null &&
    project.projectName !== null &&
    settings?.enabled === true &&
    settings.beta_available === true
    ? {
        projectId: project.projectId,
        projectName: project.projectName,
        canManage: teamAccess(project.owner, settings.permission_level).canManage,
        chatSessionId: project.sessionId,
      }
    : null;
}

/**
 * The card for *fence* in *project*, or *fallback*, the block as code, once there is
 * nothing to show: no project, an unreadable team, or a role that isn't in it.
 */
export function FactoryTeamCardView({
  fence,
  project,
  fallback,
  onUnpin,
}: {
  fence: Pick<TeamFence, "title" | "roles">;
  project: FactoryTeamCardProject | null | "loading";
  fallback: ReactNode;
  onUnpin?: () => void;
}) {
  const ready = project !== null && project !== "loading" ? project : null;
  // The same roster query as the board and Team panel, so the card shows the current team.
  const team = useQuery({
    ...factoryIdentitiesOptions(ready?.projectId ?? ""),
    enabled: ready !== null,
  });
  const byId = new Map(team.data?.data.map((identity) => [identity.id, identity]));
  const rows = fence.roles
    .flatMap(({ id, summary }): Row[] => {
      const identity = byId.get(id);
      return identity ? [{ identity, summary }] : [];
    })
    // The Lead comes first however the block orders it; the other roles keep the block's order.
    .sort((left, right) => Number(right.identity.is_lead) - Number(left.identity.is_lead));
  // Each badge shows the harness the role's session runs on. That's all the card needs, so
  // the read doesn't ask the server to refresh the session's runner-backed state.
  const sessions = useQueries({
    queries: rows.map(({ identity: { active_session_id: sessionId } }) => ({
      ...sessionQueryOptions(sessionId),
      queryFn: () => getSessionSlim(sessionId as string),
      // A session the viewer can't read stays unbadged, not one read per remount.
      retryOnMount: false,
    })),
  });
  const title = fence.title ?? DEFAULT_TEAM_TITLE;
  // A read only counts as loading while a request is out: a failed or disabled one, or one
  // paused while the browser is offline, never leaves the card loading.
  const loading = project === "loading" || (team.isPending && team.fetchStatus === "fetching");
  if (loading) return <TeamCardFrame title={title} status="Loading…" />;
  // A role the block names but the team doesn't have, such as another project's, isn't shown.
  // A failed refetch keeps the last team read, so a shown card stays a card.
  if (ready === null || team.data === undefined || rows.length !== fence.roles.length)
    return fallback;
  return (
    <TeamCardFrame
      title={title}
      status={rows.length === 1 ? "1 role" : `${rows.length} roles`}
      onUnpin={onUnpin}
    >
      {/* Not ul/li: the chat's markdown list styles would indent each row. */}
      <div
        role="list"
        className="divide-y divide-border overflow-hidden rounded-md border border-border bg-background"
      >
        {rows.map(({ identity, summary }, index) => {
          const session = sessions[index]?.data;
          return (
            <TeamRow
              key={identity.id}
              identity={identity}
              summary={summary}
              harness={
                session?.harness
                  ? { name: session.agentName ?? "", harness: session.harness }
                  : null
              }
              project={ready}
            />
          );
        })}
      </div>
    </TeamCardFrame>
  );
}

/** The same shell as the mandate proposal card: an icon, the title and its status. */
function TeamCardFrame({
  title,
  status,
  onUnpin,
  children,
}: {
  title: string;
  status: string;
  onUnpin?: () => void;
  children?: ReactNode;
}) {
  return (
    <section
      aria-label={title}
      aria-busy={children === undefined}
      data-testid="factory-team-card"
      className={cn(
        "not-prose my-1 flex flex-col gap-2 rounded-md border border-border bg-muted/30 px-3 py-2",
        TOOL_SURFACE_WIDTH_CLASS,
      )}
    >
      <div className="flex flex-wrap items-center gap-x-1.5 gap-y-1 text-sm">
        <UsersIcon className="size-3.5 shrink-0 text-muted-foreground" aria-hidden />
        <span className="font-medium">{title}</span>
        <span className="text-muted-foreground">· {status}</span>
        {onUnpin && (
          <Button
            size="icon-sm"
            variant="ghost"
            className="-my-1 ml-auto size-6 text-muted-foreground"
            aria-label="Unpin the team card"
            onClick={onUnpin}
          >
            <XIcon className="size-3.5" />
          </Button>
        )}
      </div>
      {children}
    </section>
  );
}

/** The note beside a row's name for a role with no live session. */
function rowStatus(identity: ProjectIdentity): string | null {
  if (identity.retired !== null) return "Retired";
  if (identity.active_session_id === null) return "No session yet";
  return null;
}

function TeamRow({
  identity,
  summary,
  harness,
  project,
}: {
  identity: ProjectIdentity;
  summary: string;
  harness: { name: string; harness: string } | null;
  project: FactoryTeamCardProject;
}) {
  const retired = identity.retired !== null;
  const harnessName = harness ? harnessDisplayName(harness.harness, harness.name) : null;
  const harnessId = useId();
  const status = rowStatus(identity);
  const editor = projectLink(project, (base) => agentTeamsSearch(base, identity.id).toString());
  // Viewers who can't manage the team get the editor's read-only view.
  const action = project.canManage ? "Edit" : "View";
  return (
    <div
      role="listitem"
      className="relative flex items-center gap-3 px-3 py-2 hover:bg-muted/50"
      data-testid="factory-team-row"
    >
      <span aria-hidden className="relative inline-flex shrink-0">
        <FactoryAvatar
          name={identity.name}
          colorKey={identity.id}
          className={cn("size-8 [&_[data-slot=avatar-fallback]]:text-xs", retired && "opacity-50")}
        />
        {harness && (
          <span
            title={harnessName ?? undefined}
            data-testid="factory-team-harness"
            className="absolute -right-1 -bottom-1 grid size-4 place-items-center rounded-full border border-border/70 bg-background"
          >
            <ComposerAgentIcon agent={harness} className="size-2.5" />
          </span>
        )}
      </span>
      <span className="flex min-w-0 flex-1 flex-col">
        {/* The status sits on the name's line, so the summary below keeps the row's width. */}
        <span className="flex min-w-0 items-baseline gap-1.5">
          {/* The whole row opens the role in the team editor. */}
          <Link
            to={editor}
            state={project.chatSessionId ? teamEditorReturnState(project.chatSessionId) : null}
            title={harnessName ? `${action} role · ${harnessName}` : `${action} role`}
            aria-describedby={harnessName ? harnessId : undefined}
            aria-label={`${action} ${identity.name}`}
            className={cn(
              "truncate text-sm font-medium outline-none after:absolute after:inset-0 focus-visible:after:outline-2 focus-visible:after:-outline-offset-2 focus-visible:after:outline-ring",
              retired ? "text-muted-foreground" : "text-foreground",
            )}
          >
            {identity.name}
          </Link>
          {harnessName && (
            <span id={harnessId} className="sr-only">
              {harnessName}
            </span>
          )}
          {status && <span className="shrink-0 text-xs text-muted-foreground">· {status}</span>}
        </span>
        {/* Wraps in full: the format's length cap keeps it to a few lines in the side panel. */}
        <span className="text-xs break-words text-muted-foreground">{summary}</span>
      </span>
      <ChevronRightIcon aria-hidden className="size-4 shrink-0 text-muted-foreground" />
    </div>
  );
}

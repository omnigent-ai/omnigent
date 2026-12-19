// The "team is ready" card a Lead's `factory-team` block renders as. The block names roles by
// id; their names, avatars, harnesses and state come from the project's current team.
import { useQueries, useQuery } from "@tanstack/react-query";
import { ChevronRightIcon, UsersIcon } from "lucide-react";
import type { ReactNode } from "react";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { Button } from "@/components/ui/button";
import { sessionQueryOptions } from "@/hooks/useSession";
import { factoryKeys, listIdentities, type ProjectIdentity } from "@/lib/factoryApi";
import type { TeamFence } from "@/lib/factoryFences";
import { Link } from "@/lib/routing";
import { getSessionSlim } from "@/lib/sessionsApi";
import { cn } from "@/lib/utils";
import { FactoryAvatar } from "@/projectHome/FactoryAvatar";
import { agentTeamsSearch } from "@/projectHome/FactoryProjectRules";
import { teamAccess } from "@/projectHome/FactoryTeamDialog";
import {
  PROJECT_ID_PARAM,
  projectBoardSessionPanelSearch,
  projectHomePath,
} from "@/projectHome/projectHomeNavigation";
import { TOOL_SURFACE_WIDTH_CLASS } from "./toolSurface";
import { useFenceCardProject } from "./useFenceCardProject";

export const DEFAULT_TEAM_TITLE = "Your team is ready";

/** The session's project as the card needs it; `canManage` shows each role's Edit. */
export interface FactoryTeamCardProject {
  projectId: string;
  projectName: string;
  canManage: boolean;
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
export function FactoryTeamCard({ fence, fallback }: { fence: TeamFence; fallback: ReactNode }) {
  const project = useFenceCardProject();
  const settings = project.settings.data;
  // Edit opens the Rules view's team editor, which only beta projects have.
  const shown = project.loading
    ? "loading"
    : project.projectId !== null &&
        project.projectName !== null &&
        settings?.enabled === true &&
        settings.beta_available === true
      ? {
          projectId: project.projectId,
          projectName: project.projectName,
          canManage: teamAccess(project.owner, settings.permission_level).canManage,
        }
      : null;
  return <FactoryTeamCardView fence={fence} project={shown} fallback={fallback} />;
}

/**
 * The card for *fence* in *project*, or *fallback*, the block as code, once there is
 * nothing to show: no project, an unreadable team, or a role that isn't in it.
 */
export function FactoryTeamCardView({
  fence,
  project,
  fallback,
}: {
  fence: Pick<TeamFence, "title" | "roles">;
  project: FactoryTeamCardProject | null | "loading";
  fallback: ReactNode;
}) {
  const ready = project !== null && project !== "loading" ? project : null;
  // The same roster query as the board and Team panel, so the card shows the current team.
  const team = useQuery({
    queryKey: factoryKeys.identities(ready?.projectId ?? ""),
    queryFn: () => listIdentities(ready!.projectId),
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
    <TeamCardFrame title={title} status={rows.length === 1 ? "1 role" : `${rows.length} roles`}>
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
  children,
}: {
  title: string;
  status: string;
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
      </div>
      {children}
    </section>
  );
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
  const sessionId = retired ? null : identity.active_session_id;
  const chat =
    sessionId !== null
      ? projectLink(project, (base) => projectBoardSessionPanelSearch(base, sessionId))
      : null;
  const editor = projectLink(project, (base) => agentTeamsSearch(base, identity.id).toString());
  return (
    <div
      role="listitem"
      className={cn(
        "relative flex items-center gap-3 px-3 py-2",
        chat !== null && "hover:bg-muted/50",
      )}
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
            data-testid="factory-team-harness"
            className="absolute -right-1 -bottom-1 grid size-4 place-items-center rounded-full border border-border/70 bg-background"
          >
            <ComposerAgentIcon agent={harness} className="size-2.5" />
          </span>
        )}
      </span>
      <span className="flex min-w-0 flex-1 flex-col">
        {chat !== null ? (
          // The whole row opens the chat; Edit sits above this link.
          <Link
            to={chat}
            title="Open chat"
            className="truncate text-sm font-medium text-foreground outline-none after:absolute after:inset-0 focus-visible:after:outline-2 focus-visible:after:-outline-offset-2 focus-visible:after:outline-ring"
          >
            {identity.name}
          </Link>
        ) : (
          // The status sits on the name's line, so the summary below keeps the row's width.
          <span className="flex min-w-0 items-baseline gap-1.5">
            <span
              className={cn(
                "truncate text-sm font-medium",
                retired ? "text-muted-foreground" : "text-foreground",
              )}
            >
              {identity.name}
            </span>
            <span className="shrink-0 text-xs text-muted-foreground">
              · {retired ? "Retired" : "No session yet"}
            </span>
          </span>
        )}
        {/* Wraps in full: the format's length cap keeps it to a few lines in the side panel. */}
        <span className="text-xs break-words text-muted-foreground">{summary}</span>
      </span>
      {project.canManage && (
        <Button
          asChild
          variant="ghost"
          size="xs"
          className="relative z-10 shrink-0 text-muted-foreground hover:text-foreground"
        >
          <Link to={editor} aria-label={`Edit ${identity.name}`}>
            Edit
          </Link>
        </Button>
      )}
      {/* Kept as space when there's no chat, so every row's Edit lines up. */}
      <ChevronRightIcon
        aria-hidden
        className={cn("size-4 shrink-0 text-muted-foreground", chat === null && "invisible")}
      />
    </div>
  );
}

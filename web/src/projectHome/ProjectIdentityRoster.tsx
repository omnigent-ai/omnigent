import {
  PROJECT_PANEL_ROW,
  PROJECT_PANEL_LIST,
  ProjectPanelToolbar,
  ProjectPanelMessage,
  ProjectPanelError,
  useProjectPanelCount,
} from "./ProjectPanelLayout";
import { useState } from "react";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ChevronRightIcon, UserPlusIcon, UsersIcon } from "lucide-react";
import { PersonaAvatar } from "@/components/PersonaAvatar";
import { RunningDot } from "@/components/RunningDot";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { openProjectIdentitySession, type ProjectIdentity } from "@/lib/projectsApi";
import { Link, useNavigate, useSearchParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { personaPanelPath, withoutProjectTool } from "./projectHomeNavigation";
import { usePendingIdentityProposals } from "./IdentityProposalCards";
import { ProjectTeamDialog } from "./ProjectTeamDialog";
import { SetupProposalBanner, setupWaiting, useOwnersPendingSetup } from "./SetupProposalReview";
import { TeamImportDialog, TeamSetupCard, useTeamImport } from "./TeamSetupPrompt";
import { projectIdentitiesKey, useProjectIdentities } from "./useProjectIdentities";

/** Personas shown in the header; the rest open from a "+N" menu so the bar never overflows. */
export const VISIBLE_ROSTER_LIMIT = 4;

/** The count of proposed instruction changes waiting for the owner, like the Rules badge. */
function ProposalBadge({ count, className }: { count: number; className?: string }) {
  return (
    <span
      aria-hidden
      data-testid="project-team-proposals-badge"
      className={cn(
        "inline-flex h-4 min-w-4 items-center justify-center rounded-full bg-brand-accent px-1 text-[10px] leading-none font-semibold text-white tabular-nums",
        className,
      )}
    >
      {count}
    </span>
  );
}

/**
 * The project's owner-defined identities beside the Lead button. Each
 * opens its one active session (single-tracked) or starts it when it has none.
 */
export function ProjectIdentityRoster({
  projectId,
  projectName,
  leadPath,
  labelled = false,
  inline = false,
}: {
  inline?: boolean;
  projectId: string | null;
  projectName: string;
  /** Phones: the Team menu's trigger names itself, beside the Lead's avatar. */
  labelled?: boolean;
  /** The Lead leads the avatar stack (on phones, the Team menu); omit when the project has no Lead. */
  leadPath?: string;
}) {
  const isMobile = useIsMobileViewport();
  const navigate = useNavigate();
  const [search] = useSearchParams();
  const client = useQueryClient();
  const [editing, setEditing] = useState(false);
  const identities = useProjectIdentities(projectId);
  const pendingSetup = useOwnersPendingSetup(projectId);
  const teamImport = useTeamImport();
  // Persona proposals and a pending setup both wait on the owner.
  // The Lead's live setup counts only while something in it waits for the owner.
  const proposed =
    usePendingIdentityProposals(projectId) +
    (pendingSetup && setupWaiting(pendingSetup) > 0 ? 1 : 0);
  const open = useMutation({
    mutationFn: (identity: ProjectIdentity) =>
      openProjectIdentitySession(projectId as string, identity.id, identity.active_session_id),
    onSuccess: ({ session_id }) => {
      void client.invalidateQueries({ queryKey: projectIdentitiesKey(projectId) });
      // Open beside the board, like the Lead, rather than leaving the project. From the
      // tools panel the chat takes the panel's place, so the page keeps its width.
      navigate(
        personaPanelPath(
          projectId ?? projectName,
          session_id,
          inline ? withoutProjectTool(search) : search,
        ),
      );
    },
    onError: () => void client.invalidateQueries({ queryKey: projectIdentitiesKey(projectId) }),
  });
  useProjectPanelCount(
    inline && identities.data
      ? identities.data.filter((identity) => !identity.builtin).length +
          (leadPath !== undefined ? 1 : 0)
      : undefined,
  );
  if (projectId === null) return null;
  const roles = (identities.data ?? []).filter((identity) => !identity.builtin);
  const leadName = identities.data?.find((identity) => identity.builtin)?.name;
  // Keep working personas in view; otherwise the team's own order.
  const ordered = [
    ...roles.filter((identity) => identity.active_session_state === "busy"),
    ...roles.filter((identity) => identity.active_session_state !== "busy"),
  ];
  if (inline) {
    return (
      <div aria-label="Agent team">
        <ProjectPanelToolbar label="Team actions">
          <Button variant="outline" size="sm" onClick={() => setEditing(true)}>
            <UserPlusIcon />
            Edit team
            {proposed > 0 && <ProposalBadge count={proposed} />}
          </Button>
        </ProjectPanelToolbar>
        {identities.isLoading && <ProjectPanelMessage>Loading team…</ProjectPanelMessage>}
        {identities.isError && (
          <ProjectPanelError
            error={identities.error}
            hasData={identities.data !== undefined}
            message="Couldn't load the team."
            onRetry={() => void identities.refetch()}
          />
        )}
        <SetupProposalBanner projectId={projectId} className="mx-4 my-3" />
        <div className={PROJECT_PANEL_LIST}>
          {leadPath !== undefined && (
            <Button
              asChild
              variant="ghost"
              className={cn(
                "h-auto w-full justify-start rounded-none whitespace-normal",
                PROJECT_PANEL_ROW,
              )}
            >
              <Link to={leadPath} aria-label="Lead">
                <PersonaAvatar name={leadName ?? "Lead"} size="md" />
                <span className="min-w-0 flex-1">
                  <span className="block truncate text-sm font-medium">{leadName ?? "Lead"}</span>
                  <span className="block text-xs font-normal text-muted-foreground">
                    Coordinates the project
                  </span>
                </span>
                <ChevronRightIcon aria-hidden className="mt-1 size-4 text-muted-foreground" />
              </Link>
            </Button>
          )}
          {ordered.map((identity) => (
            <Button
              key={identity.id}
              variant="ghost"
              className={cn(
                "h-auto w-full justify-start rounded-none whitespace-normal",
                PROJECT_PANEL_ROW,
              )}
              aria-label={`Talk to ${identity.name}`}
              disabled={open.isPending && open.variables?.id === identity.id}
              onClick={() => open.mutate(identity)}
            >
              <PersonaAvatar name={identity.name} size="md" />
              <span className="min-w-0 flex-1">
                <span className="block truncate text-sm font-medium">{identity.name}</span>
                <span className="flex items-center gap-1.5 text-xs font-normal text-muted-foreground">
                  {identity.active_session_state === "busy" && <RunningDot />}
                  {identity.active_session_state === "busy"
                    ? "Working"
                    : identity.active_session_id
                      ? "Idle"
                      : "Ready"}
                </span>
              </span>
              <ChevronRightIcon aria-hidden className="mt-1 size-4 text-muted-foreground" />
            </Button>
          ))}
        </div>
        {!identities.isLoading &&
          !identities.isError &&
          ordered.length === 0 &&
          (leadPath === undefined ? (
            <ProjectPanelMessage>No agents yet. Use Edit team to add one.</ProjectPanelMessage>
          ) : (
            !pendingSetup && <TeamSetupCard projectId={projectId} onImport={teamImport.open} />
          ))}
        {open.error && (
          <ProjectPanelMessage error>Could not open: {open.error.message}</ProjectPanelMessage>
        )}
        <TeamImportDialog projectId={projectId} teamImport={teamImport} />
        {editing && (
          <ProjectTeamDialog
            projectId={projectId}
            projectName={projectName}
            onClose={() => setEditing(false)}
          />
        )}
      </div>
    );
  }
  if (isMobile) {
    return (
      <>
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size={labelled ? "sm" : "icon"}
              aria-label="Team"
              data-testid="project-team-menu"
              loading={open.isPending}
              className={cn(labelled && "-ml-2 h-10 gap-2 px-2")}
            >
              {labelled && leadPath !== undefined ? (
                <PersonaAvatar name={leadName ?? "Lead"} size="xs" />
              ) : (
                <UsersIcon />
              )}
              {labelled && <span className="text-optical">Team</span>}
              {ordered.some((identity) => identity.active_session_state === "busy") && (
                <RunningDot />
              )}
              {proposed > 0 && <ProposalBadge count={proposed} />}
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align={labelled ? "start" : "end"}>
            {leadPath !== undefined && (
              <DropdownMenuItem className="gap-2" onSelect={() => navigate(leadPath)}>
                <PersonaAvatar name={leadName ?? "Lead"} size="xs" />
                {leadName ?? "Lead"}
              </DropdownMenuItem>
            )}
            {ordered.map((identity) => (
              <DropdownMenuItem
                key={identity.id}
                className="gap-2"
                onSelect={() => open.mutate(identity)}
              >
                <PersonaAvatar name={identity.name} size="xs" />
                <span className="max-w-48 truncate">{identity.name}</span>
                {identity.active_session_state === "busy" && <RunningDot />}
              </DropdownMenuItem>
            ))}
            {(leadPath !== undefined || ordered.length > 0) && <DropdownMenuSeparator />}
            <DropdownMenuItem className="gap-2" onSelect={() => setEditing(true)}>
              <UsersIcon className="size-4" />
              Edit team
              {proposed > 0 && <ProposalBadge count={proposed} />}
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
        {editing && (
          <ProjectTeamDialog
            projectId={projectId}
            projectName={projectName}
            onClose={() => setEditing(false)}
          />
        )}
      </>
    );
  }
  const limit = VISIBLE_ROSTER_LIMIT;
  const visible = ordered.slice(0, limit);
  const hidden = ordered.slice(limit);
  const lead = identities.data?.find((identity) => identity.builtin);
  // Overlapping avatars; a ring in the page color separates neighbours.
  const avatarButton =
    "relative size-7 rounded-full p-0 ring-2 ring-background hover:z-10 hover:bg-transparent focus-visible:z-10";
  // Bottom-left: each avatar paints over its left neighbour, so a right-side mark would be hidden.
  const busyMark = (
    <RunningDot className="absolute -bottom-0.5 -left-0.5 size-3 rounded-full bg-background p-px" />
  );
  return (
    <div
      className="flex items-center gap-1.5"
      role="group"
      aria-label="Team members"
      data-testid="project-identity-roster"
    >
      <div className="flex items-center -space-x-1">
        {leadPath !== undefined && (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button asChild variant="ghost" className={avatarButton}>
                <Link to={leadPath} aria-label="Lead">
                  <PersonaAvatar name={leadName ?? "Lead"} className="size-7 text-[0.625rem]" />
                  {lead?.active_session_state === "busy" && busyMark}
                </Link>
              </Button>
            </TooltipTrigger>
            <TooltipContent side="bottom">
              {/* One text node: the tooltip is a flex row that would split each part into a column. */}
              <span>
                <span className="font-medium">{leadName ?? "Lead"}</span>: coordinates the board
              </span>
            </TooltipContent>
          </Tooltip>
        )}
        {visible.map((identity) => {
          const busy = identity.active_session_state === "busy";
          const pending = open.isPending && open.variables?.id === identity.id;
          return (
            <Tooltip key={identity.id}>
              <TooltipTrigger asChild>
                <Button
                  type="button"
                  variant="ghost"
                  className={avatarButton}
                  aria-label={`Talk to ${identity.name}${busy ? " (working)" : ""}`}
                  data-testid="project-identity-button"
                  disabled={pending}
                  onClick={() => open.mutate(identity)}
                >
                  <PersonaAvatar name={identity.name} className="size-7 text-[0.625rem]" />
                  {(busy || pending) && busyMark}
                </Button>
              </TooltipTrigger>
              <TooltipContent side="bottom">
                <span>
                  <span className="font-medium">{identity.name}</span>
                  {": "}
                  {busy
                    ? "working; open its session"
                    : identity.active_session_id
                      ? "open its session"
                      : "start a session"}
                  {identity.router && ". It receives ticket events and escalations."}
                </span>
              </TooltipContent>
            </Tooltip>
          );
        })}
        {hidden.length > 0 && (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                aria-label={`${hidden.length} more team members`}
                data-testid="project-identity-more"
                className={cn(
                  avatarButton,
                  "bg-muted text-[0.625rem] font-semibold text-muted-foreground tabular-nums hover:bg-accent",
                )}
              >
                +{hidden.length}
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              {hidden.map((identity) => (
                <DropdownMenuItem
                  key={identity.id}
                  className="gap-2"
                  onSelect={() => open.mutate(identity)}
                >
                  <PersonaAvatar name={identity.name} size="xs" />
                  <span className="max-w-48 truncate">{identity.name}</span>
                  {identity.active_session_state === "busy" && <RunningDot />}
                </DropdownMenuItem>
              ))}
            </DropdownMenuContent>
          </DropdownMenu>
        )}
      </div>
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            aria-label={
              proposed > 0
                ? `Edit the team, ${proposed} proposed ${proposed === 1 ? "change" : "changes"}`
                : "Add a team member"
            }
            data-testid="project-edit-team"
            className="relative size-7 rounded-full border border-dashed border-muted-foreground/50 p-0 text-muted-foreground hover:border-foreground/60 hover:bg-transparent hover:text-foreground"
            onClick={() => setEditing(true)}
          >
            <UserPlusIcon className="size-3.5" />
            {proposed > 0 && (
              <ProposalBadge count={proposed} className="absolute -top-1.5 -right-1.5" />
            )}
          </Button>
        </TooltipTrigger>
        <TooltipContent side="bottom">
          {open.error
            ? `Could not open: ${open.error.message}`
            : proposed > 0
              ? `${proposed} proposed ${proposed === 1 ? "change" : "changes"} to the team's instructions wait for you`
              : "Add a team member or edit the team"}
        </TooltipContent>
      </Tooltip>
      {editing && (
        <ProjectTeamDialog
          projectId={projectId}
          projectName={projectName}
          onClose={() => setEditing(false)}
        />
      )}
    </div>
  );
}

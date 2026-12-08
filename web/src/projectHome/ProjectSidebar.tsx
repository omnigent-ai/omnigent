import { ProjectPanelLayout } from "./ProjectPanelLayout";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useResizablePanel } from "@/hooks/useResizablePanel";
import { CalendarClockIcon, FolderOpenIcon, UsersIcon } from "lucide-react";
import { useId, useRef } from "react";
import { useQuery } from "@tanstack/react-query";
import { Spinner } from "@/components/ui/spinner";
import { factoryKeys, getFactorySettings } from "@/lib/factoryApi";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useSearchParams, useReplaceSearchParams } from "@/lib/routing";
import { cn } from "@/lib/utils";
import { FactoryTeamButton, teamAccess } from "./FactoryTeamDialog";
import { ProjectIdentityRoster } from "./ProjectIdentityRoster";
import { useFactoryProject } from "./useFactoryProject";
import { useProjectRecord } from "./useProjectAgentSession";
import {
  PROJECT_TOOL_PARAM,
  projectOrchestratorPath,
  withoutProjectTool,
} from "./projectHomeNavigation";
import { ProjectAutomations } from "./ProjectAutomations";
import { ProjectFilesView } from "./ProjectFilesView";
import { useTicketProject } from "./useProjectTickets";

export const PROJECT_PANELS = [
  { id: "files", label: "Files", Icon: FolderOpenIcon },
  { id: "automations", label: "Automations", Icon: CalendarClockIcon },
  { id: "team", label: "Agent team", Icon: UsersIcon },
] as const;
type ProjectPanel = (typeof PROJECT_PANELS)[number]["id"];

// The header's phone menu opens tools by this parameter too.
export { PROJECT_TOOL_PARAM };

/** Project tools stay beside the main view, with a rail visible when collapsed. */
export function ProjectSidebar({ projectName }: { projectName: string }) {
  const [search] = useSearchParams();
  const replaceSearch = useReplaceSearchParams();
  const { projectId } = useTicketProject(projectName);
  const panelId = useId();
  const rail = useRef<HTMLDivElement>(null);
  const legacyTab = search.get("tab");
  const selected = search.get(PROJECT_TOOL_PARAM) ?? (legacyTab === "files" ? legacyTab : null);
  const active = PROJECT_PANELS.find((panel) => panel.id === selected);
  const { panelWidth, handleProps, isDesktop } = useResizablePanel(
    !!active,
    32,
    364,
    "projectToolsPanelWidthPx",
  );
  const teamProject = useProjectRecord(active?.id === "team" ? projectId : null).data;
  const factory = useFactoryProject(projectName);
  // A phone has no room for the rail: its menu opens a tool, which then fills the screen.
  const phone = useIsMobileViewport();
  function selectPanel(panel: ProjectPanel | null) {
    if (panel === null)
      rail.current?.querySelector<HTMLButtonElement>('[aria-selected="true"]')?.focus();
    const next = new URLSearchParams(search);
    if (legacyTab === "files") next.delete("tab");
    if (panel) next.set(PROJECT_TOOL_PARAM, panel);
    else next.delete(PROJECT_TOOL_PARAM);
    replaceSearch(next);
  }
  if (phone && !active) return null;
  return (
    <aside
      aria-label="Project sidebar"
      className={cn(
        "flex min-h-0 shrink-0 border-l border-border bg-background",
        phone && "fixed inset-0 z-50 border-l-0",
      )}
      style={{
        width: active && !phone ? panelWidth : undefined,
        paddingTop: "var(--omnigent-inset-top, 0px)",
        paddingBottom: "var(--omnigent-inset-bottom, 0px)",
      }}
    >
      {active && (
        <section
          id={panelId}
          role="tabpanel"
          aria-label={active.label}
          className={cn(
            "relative flex min-h-0 min-w-0 flex-1 flex-col",
            !phone && "w-[min(26rem,calc(100vw-6rem))] border-r border-border",
          )}
          onKeyDown={(event) => {
            if (event.key === "Escape" && !event.defaultPrevented) {
              event.preventDefault();
              event.stopPropagation();
              selectPanel(null);
            }
          }}
        >
          {isDesktop && !phone && (
            <div
              {...handleProps}
              aria-label="Resize project sidebar"
              className="group/resize absolute inset-y-0 -left-1 z-10 flex w-2 cursor-col-resize items-center justify-center outline-none"
            >
              <span className="h-9 w-0.5 rounded-full bg-muted-foreground/30 opacity-0 group-hover/resize:opacity-100 group-focus-visible/resize:opacity-100" />
            </div>
          )}
          <ProjectPanelLayout
            key={active.id}
            title={active.label}
            onClose={() => selectPanel(null)}
          >
            {active.id === "team" && factory.projectId !== null && (
              <FactoryTeamPanel
                projectId={factory.projectId}
                projectName={projectName}
                owner={factory.owner}
              />
            )}
            {active.id === "team" &&
              factory.projectId === null &&
              (projectId ? (
                <ProjectIdentityRoster
                  projectId={projectId}
                  projectName={projectName}
                  leadPath={
                    teamProject?.lead_removed
                      ? undefined
                      : projectOrchestratorPath(projectId, withoutProjectTool(search))
                  }
                  inline
                />
              ) : (
                <p className="text-sm text-muted-foreground">
                  Create this project to set up its agent team.
                </p>
              ))}
            {active.id === "files" && (
              <ProjectFilesView projectId={projectId ?? null} projectName={projectName} />
            )}
            {active.id === "automations" && (
              <ProjectAutomations projectId={projectId ?? null} inline />
            )}
          </ProjectPanelLayout>
        </section>
      )}
      <div
        ref={rail}
        hidden={phone}
        role="tablist"
        aria-label="Project tools"
        aria-orientation="vertical"
        className="flex w-13 shrink-0 flex-col items-center gap-1 p-2"
      >
        {PROJECT_PANELS.map(({ id, label, Icon }, index) => (
          <Tooltip key={id}>
            <TooltipTrigger asChild>
              <button
                type="button"
                role="tab"
                aria-label={label}
                aria-selected={active?.id === id}
                aria-expanded={active?.id === id}
                aria-controls={active?.id === id ? panelId : undefined}
                tabIndex={active ? (active.id === id ? 0 : -1) : index === 0 ? 0 : -1}
                className={cn(
                  "relative flex size-9 items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring",
                  active?.id === id && "bg-muted text-foreground",
                )}
                onClick={() => selectPanel(active?.id === id ? null : id)}
                onKeyDown={(event) => {
                  const offset = event.key === "ArrowDown" ? 1 : event.key === "ArrowUp" ? -1 : 0;
                  if (!offset && event.key !== "Home" && event.key !== "End") return;
                  event.preventDefault();
                  const nextIndex =
                    event.key === "Home"
                      ? 0
                      : event.key === "End"
                        ? PROJECT_PANELS.length - 1
                        : (index + offset + PROJECT_PANELS.length) % PROJECT_PANELS.length;
                  const buttons = event.currentTarget
                    .closest('[role="tablist"]')
                    ?.querySelectorAll<HTMLButtonElement>('[role="tab"]');
                  buttons?.[nextIndex]?.focus();
                  selectPanel(PROJECT_PANELS[nextIndex].id);
                }}
              >
                <Icon aria-hidden className="size-4" />
              </button>
            </TooltipTrigger>
            <TooltipContent side="left">{label}</TooltipContent>
          </Tooltip>
        ))}
      </div>
    </aside>
  );
}

/** Where Factory runs the project, its own Team holds the Lead, the roles and the mandate. */
function FactoryTeamPanel({
  projectId,
  projectName,
  owner,
}: {
  projectId: string;
  projectName: string;
  owner: boolean;
}) {
  // Same query as useFactoryProject's, so the page shares one settings read.
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId),
    queryFn: () => getFactorySettings(projectId),
    retry: false,
    staleTime: 30_000,
  });
  if (settings.data === undefined)
    return settings.isError ? (
      <p role="alert" className="text-sm text-muted-foreground">
        Couldn&apos;t load this project&apos;s team.
      </p>
    ) : (
      <Spinner aria-label="Loading the team" className="text-muted-foreground" />
    );
  return (
    <div className="flex flex-col items-start gap-3">
      <p className="text-sm text-muted-foreground">
        Factory runs this project&apos;s agents. Open its Team for the Lead, the roles and the
        mandate.
      </p>
      <FactoryTeamButton
        projectId={projectId}
        projectName={projectName}
        settings={settings.data}
        access={teamAccess(owner, settings.data.permission_level)}
      />
    </div>
  );
}

// A Factory board's project tools open from tabs on its right edge.
// The open tool is the `tool` search parameter; the panel's width persists.
// On desktop the rail and open tool run the window's full height, beside the shell header.
// Phones have no rail: a tool fills the screen.

import {
  useId,
  useLayoutEffect,
  useState,
  type KeyboardEvent,
  type ReactNode,
  type RefObject,
} from "react";
import { BrainIcon, ClockIcon, FolderIcon, MessageCircleIcon, UsersIcon } from "lucide-react";
import { create } from "zustand";
import { useQuery } from "@tanstack/react-query";
import { ComposerAgentIcon } from "@/components/ComposerAgentIcon";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useResizablePanel } from "@/hooks/useResizablePanel";
import { sessionQueryOptions } from "@/hooks/useSession";
import { useProjects } from "@/hooks/useConversations";
import type { Session } from "@/lib/types";
import { cn } from "@/lib/utils";
import { useParams, useSearchParams } from "@/lib/routing";
import { AttentionDot } from "./FactoryAttentionBadges";
import { FactoryAvatar } from "./FactoryAvatar";
import { useProjectLeadToggle } from "./ProjectLeadButton";
import { PROJECT_LEAD_TRIGGER_ATTRIBUTE, PROJECT_ID_PARAM } from "./projectHomeNavigation";
import { resolvedSharedProjectId, sharedProjectLookupOptions } from "./useFactoryProject";

/**
 * The tools in tab order. A tool marked unavailable keeps its entry but leaves the rail; a board
 * can also make a tool unavailable at runtime (see `unavailableTools`).
 * Files never shares the board with a ticket, so it takes Escape first; Team and Automations sit
 * beside a ticket and leave Escape to it. A `dialog` tool opens over the board instead of beside it.
 */
export const FACTORY_PROJECT_TOOLS = [
  {
    id: "files",
    label: "Files",
    Icon: FolderIcon,
    available: true,
    ownsEscape: true,
    dialog: false,
  },
  { id: "team", label: "Team", Icon: UsersIcon, available: true, ownsEscape: false, dialog: false },
  {
    id: "memory",
    label: "Memory",
    Icon: BrainIcon,
    available: true,
    ownsEscape: false,
    dialog: true,
  },
  {
    id: "automations",
    label: "Automations",
    Icon: ClockIcon,
    available: true,
    ownsEscape: false,
    dialog: false,
  },
] as const;
export type FactoryProjectToolId = (typeof FACTORY_PROJECT_TOOLS)[number]["id"];

/** The `unavailableTools` default: every tool is available. */
export const NO_UNAVAILABLE_TOOLS: ReadonlySet<FactoryProjectToolId> =
  new Set<FactoryProjectToolId>();
const NO_ATTENTION: Partial<Record<FactoryProjectToolId, string>> = {};

/** The narrowest a tool panel gets; the board keeps this much room beside it. */
export const FACTORY_PROJECT_TOOL_MIN_WIDTH_PX = 320;
const BOARD_MIN_WIDTH_PX = 320;
const TOOL_MAX_WIDTH_PX = 640;
const TOOL_DEFAULT_WIDTH_PX = 448;
const TABS_WIDTH = "3.25rem";

/** The board's room below the shell header, which the project page adds to its clearance. */
export const FACTORY_BOARD_EXTRA_TOP = "0.5rem";
// The tools rise through the page's header clearance to the window's top.
const TOOLS_RISE = `calc(-1 * (${FACTORY_BOARD_EXTRA_TOP} + var(--omnigent-header-height)))`;

interface ProjectToolsColumnState {
  width: string | null;
  setWidth: (width: string | null) => void;
}

/** The desktop tools column's width as a CSS length, which the shell header keeps clear of. */
export const useProjectToolsColumnStore = create<ProjectToolsColumnState>((set) => ({
  width: null,
  setWidth: (width) => set({ width }),
}));
const KEY_STEPS: Partial<Record<string, -1 | 1>> = {
  ArrowUp: -1,
  ArrowLeft: -1,
  ArrowDown: 1,
  ArrowRight: 1,
};

/** Whether a tool opens as a dialog, which leaves the board's layout as it is. */
export function isDialogProjectTool(tool: FactoryProjectToolId | null): boolean {
  return FACTORY_PROJECT_TOOLS.some((entry) => entry.id === tool && entry.dialog);
}

/**
 * The available tool a `tool` parameter names, not counting `unavailableTools`; anything else
 * opens no tool.
 */
export function availableProjectTool(
  value: string | null,
  unavailableTools: ReadonlySet<FactoryProjectToolId> = NO_UNAVAILABLE_TOOLS,
): FactoryProjectToolId | null {
  return (
    FACTORY_PROJECT_TOOLS.find(
      (tool) => tool.available && !unavailableTools.has(tool.id) && tool.id === value,
    )?.id ?? null
  );
}

/**
 * The board and ticket panel, with the open tool's panel beside them and the tab rail at the
 * right edge. Each panel's width is bounded by the container it measures.
 */
export function FactoryProjectToolsRail({
  children,
  boardAndTicketRef,
  innerRef,
  tabsRef,
  selectedTool,
  onSelectTool,
  ticketPanelWidthPx,
  coversTicket = false,
  renderTool,
  unavailableTools = NO_UNAVAILABLE_TOOLS,
  attention = NO_ATTENTION,
  onLeadOpen,
}: {
  children: ReactNode;
  /** The wrapper around the board and ticket panel, which bounds the ticket's width. */
  boardAndTicketRef: RefObject<HTMLDivElement | null>;
  /** The row holding the board, ticket and tool panel, which bounds the tool's width. */
  innerRef: RefObject<HTMLDivElement | null>;
  tabsRef: RefObject<HTMLDivElement | null>;
  /** The tool whose panel shows, or null. */
  selectedTool: FactoryProjectToolId | null;
  onSelectTool: (tool: FactoryProjectToolId | null) => void;
  /** The ticket panel's width when one is open, which the tool panel keeps clear of. */
  ticketPanelWidthPx: number | undefined;
  /** Whether the open tool covers the ticket, which is then inert and can't take Escape. */
  coversTicket?: boolean;
  renderTool: (tool: FactoryProjectToolId) => ReactNode;
  /** Tools this board can't offer right now, which leave the rail. */
  unavailableTools?: ReadonlySet<FactoryProjectToolId>;
  /** What waits on the viewer in a tool, which marks its tab and joins the tab's name. */
  attention?: Partial<Record<FactoryProjectToolId | "lead", string>>;
  /** Runs just before the Lead's chat opens, for closing anything it replaces. */
  onLeadOpen?: () => void;
}) {
  const phone = useIsMobileViewport();
  const { projectName = "" } = useParams<{ projectName: string }>();
  const [search] = useSearchParams();
  const projects = useProjects({ enabled: false });
  // Reads the board's lookup without fetching; the shared options keep any refetch real.
  const shared = useQuery({ ...sharedProjectLookupOptions(projectName), enabled: false });
  const projectId =
    search.get(PROJECT_ID_PARAM) ??
    projects.data?.find((project) => project.name === projectName)?.id ??
    resolvedSharedProjectId(shared);
  // Wider screens open the Lead from here, so the board view reads the roster; phones use
  // the header's button instead.
  const leadToggle = useProjectLeadToggle(projectId ?? "", {
    enabled: Boolean(projectId) && !phone && !search.has("tab"),
    onOpen: onLeadOpen,
  });
  const { lead } = leadToggle;
  const leadSessionId = projectId ? leadToggle.sessionId : null;
  const leadOpen = Boolean(leadSessionId) && leadToggle.open;
  const leadAttention = attention.lead;
  const leadLabel = leadAttention ? `Lead chat: ${leadAttention}` : "Lead chat";
  // Reads the Lead session's harness only from the cache, so the badge never adds a request.
  // It shares useSession's options so an invalidation refetch still runs the real fetch.
  const { data: leadSession } = useQuery<Session>({
    ...sessionQueryOptions(leadSessionId ?? null),
    enabled: false,
  });
  const panelId = useId();
  const tools = FACTORY_PROJECT_TOOLS.filter(
    (tool) => tool.available && !unavailableTools.has(tool.id),
  );
  const activeTool = tools.find((tool) => tool.id === selectedTool);
  const panelTool = activeTool?.dialog ? undefined : activeTool;
  // The roving tab stop follows focus; until a tab is focused, it's the open tool's tab.
  const [focusedTab, setFocusedTab] = useState<number | null>(null);
  const selectedIndex = tools.findIndex((tool) => tool.id === selectedTool);
  const tabStop = focusedTab ?? Math.max(0, selectedIndex);
  const resize = useResizablePanel(
    panelTool !== undefined && !phone,
    40,
    FACTORY_PROJECT_TOOL_MIN_WIDTH_PX,
    "factoryProjectToolPanelWidthPx",
    {
      containerRef: innerRef,
      minSiblingWidthPx: BOARD_MIN_WIDTH_PX + (ticketPanelWidthPx ?? 0),
      maxWidthPx: TOOL_MAX_WIDTH_PX,
      defaultWidthPx: TOOL_DEFAULT_WIDTH_PX,
      label: "Resize project tools panel",
    },
  );
  const columnWidth = phone ? null : `calc(${resize.panelWidth ?? 0}px + ${TABS_WIDTH})`;
  const setColumnWidth = useProjectToolsColumnStore((state) => state.setWidth);
  useLayoutEffect(() => setColumnWidth(columnWidth), [columnWidth, setColumnWidth]);
  useLayoutEffect(() => () => setColumnWidth(null), [setColumnWidth]);

  // Arrow keys and Home/End move focus along the rail; Enter or Space opens the tab. Opening
  // on arrow would move focus into a panel and close a ticket on every pass.
  function moveFocus(event: KeyboardEvent<HTMLButtonElement>, index: number) {
    const step = KEY_STEPS[event.key];
    let next: number;
    if (event.key === "Home") next = 0;
    else if (event.key === "End") next = tools.length - 1;
    else if (step !== undefined) next = (index + step + tools.length) % tools.length;
    else return;
    event.preventDefault();
    const buttons = event.currentTarget
      .closest('[role="tablist"]')
      ?.querySelectorAll<HTMLButtonElement>('[role="tab"]');
    buttons?.[next]?.focus();
  }

  const tabs = phone ? null : (
    <div
      ref={tabsRef}
      // Collapsed, the tabs carry the sidebar's left edge; an open panel carries it otherwise.
      className={cn("flex shrink-0 flex-col items-center gap-1 p-2", !panelTool && "border-l")}
      style={{ width: TABS_WIDTH, marginTop: TOOLS_RISE }}
    >
      {leadSessionId && (
        <Tooltip>
          <TooltipTrigger asChild>
            <button
              type="button"
              aria-label={leadLabel}
              aria-pressed={leadOpen}
              aria-controls={leadOpen ? "project-session-panel" : undefined}
              {...{ [PROJECT_LEAD_TRIGGER_ATTRIBUTE]: "" }}
              className={cn(
                "relative flex size-9 cursor-pointer items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring",
                leadOpen && "bg-muted text-foreground",
              )}
              onClick={() => void leadToggle.toggle()}
            >
              {lead?.name ? (
                <span aria-hidden className="relative inline-flex" data-testid="rail-lead-avatar">
                  <FactoryAvatar name={lead.name} colorKey={lead.id} className="size-6" />
                  {leadSession?.harness && (
                    <span className="absolute -right-1 -bottom-1 grid size-3.5 place-items-center rounded-full border border-border/70 bg-background">
                      <ComposerAgentIcon
                        agent={{ name: leadSession.agentName ?? "", harness: leadSession.harness }}
                        className="size-2.5"
                      />
                    </span>
                  )}
                </span>
              ) : (
                <MessageCircleIcon aria-hidden className="size-4" />
              )}
              {leadAttention && <AttentionDot corner />}
            </button>
          </TooltipTrigger>
          <TooltipContent side="left">{leadLabel}</TooltipContent>
        </Tooltip>
      )}
      <div
        role="tablist"
        aria-label="Project tools"
        aria-orientation="vertical"
        className="flex flex-col items-center gap-1"
      >
        {tools.map((tool, index) => {
          const selected = tool.id === selectedTool;
          const needs = attention[tool.id];
          const name = needs ? `${tool.label}: ${needs}` : tool.label;
          return (
            <Tooltip key={tool.id}>
              <TooltipTrigger asChild>
                <button
                  type="button"
                  role="tab"
                  aria-label={name}
                  aria-selected={selected}
                  aria-controls={selected && !tool.dialog ? panelId : undefined}
                  tabIndex={index === tabStop ? 0 : -1}
                  className={cn(
                    "relative flex size-9 cursor-pointer items-center justify-center rounded-md text-muted-foreground hover:bg-muted hover:text-foreground focus-visible:outline-2 focus-visible:outline-ring",
                    selected && "bg-muted text-foreground",
                  )}
                  onClick={() => onSelectTool(selected ? null : tool.id)}
                  onFocus={() => setFocusedTab(index)}
                  onKeyDown={(event) => moveFocus(event, index)}
                >
                  <tool.Icon aria-hidden className="size-4" />
                  {needs && <AttentionDot corner />}
                </button>
              </TooltipTrigger>
              <TooltipContent side="left">{name}</TooltipContent>
            </Tooltip>
          );
        })}
      </div>
    </div>
  );

  const panel = panelTool && (
    <section
      id={panelId}
      role="tabpanel"
      aria-label={panelTool.label}
      data-escape-owner={panelTool.ownsEscape || coversTicket ? "" : undefined}
      className={cn(
        "flex min-h-0 min-w-0 flex-col bg-background",
        phone ? "fixed inset-0 z-50" : "relative shrink-0 border-l",
      )}
      style={
        phone
          ? {
              paddingTop: "var(--omnigent-inset-top, 0px)",
              paddingBottom: "var(--omnigent-inset-bottom, 0px)",
            }
          : { width: resize.panelWidth, marginTop: TOOLS_RISE }
      }
    >
      {!phone && (
        <div
          {...resize.handleProps}
          className="absolute inset-y-0 -left-1 z-20 w-2 touch-none cursor-col-resize rounded hover:bg-primary/15 focus-visible:bg-primary/15 focus-visible:outline-2 focus-visible:outline-ring"
        />
      )}
      {renderTool(panelTool.id)}
    </section>
  );

  return (
    <div className="flex min-h-0 min-w-0 flex-1">
      <div ref={innerRef} className="flex min-h-0 min-w-0 flex-1">
        <div ref={boardAndTicketRef} className="flex min-h-0 min-w-0 flex-1">
          {children}
        </div>
        {panel}
      </div>
      {tabs}
      {activeTool?.dialog && renderTool(activeTool.id)}
    </div>
  );
}

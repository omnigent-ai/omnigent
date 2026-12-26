// One row in the Tasks list, rendered as a CARD (border + subtle background +
// rounded corners + internal padding; the list stacks these with a gap). Layout:
// bold task title on line 1 (+ a small "Paused" pill when paused), a single
// muted subline on line 2 with the human-readable schedule summary ("Weekdays
// at 8:00 AM") followed by the next-run time ("· Next run in 3 hours") when
// armed.
//
// The next-run time is derived from the scheduler's authoritative `nextRunAt`
// (an ISO string the server computes): we only FORMAT the delta from that
// instant (a full-words "in N hours / days" label), never recompute WHICH
// instant is next on the client — so the "no client countdown" rule (a
// client-recomputed instant can't match the server anchor for INTERVAL>1 rules)
// is not violated. Paused rows are NOT dimmed — the title stays fully legible
// and the pill is the sole paused signal. A hover-revealed ellipsis (⋯) action
// menu (Run now / Edit / Share / Clone / Pause or Resume / Delete) sits on the right;
// right-clicking the card opens the same actions as a context menu. On an
// automation shared with the viewer the subline names its owner, and every
// action shows disabled with a tooltip saying only the owner can take it.

import {
  useId,
  useMemo,
  useState,
  type ComponentProps,
  type ComponentType,
  type ReactNode,
} from "react";
import {
  CirclePlayIcon,
  CopyIcon,
  MoreHorizontalIcon,
  PauseIcon,
  PencilIcon,
  PlayIcon,
  ShareIcon,
  Trash2Icon,
  TriangleAlertIcon,
} from "lucide-react";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useNavigate } from "@/lib/routing";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import {
  ContextMenu,
  ContextMenuContent,
  ContextMenuItem,
  ContextMenuTrigger,
} from "@/components/ui/context-menu";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { cn } from "@/lib/utils";
import { ProjectRowIcon } from "@/shell/ProjectPicker";
import { describeSchedule, formatNextRunAt } from "@/lib/scheduleText";
import { describeOmnigentEventTrigger } from "@/lib/omnigentEventTriggers";
import { isTriggerPrompt } from "./triggerTemplates";
import { automationOwnerName, isSharedWithViewer, OWNER_ONLY_REASONS } from "./ownerOnlyActions";
import { useOmnigentAnalytics } from "@/lib/analytics";
import {
  FactoryWatcherProvider,
  useFactoryWatcher,
  FACTORY_WATCHER_SETTINGS_MESSAGE,
} from "@/hooks/useFactoryWatcher";
import type { ScheduledTask } from "@/lib/scheduledTasksApi";

export function ScheduledTaskRow(props: ComponentProps<typeof ScheduledTaskRowContent>) {
  return (
    <FactoryWatcherProvider task={props.task}>
      <ScheduledTaskRowContent {...props} />
    </FactoryWatcherProvider>
  );
}

function ScheduledTaskRowContent({
  task,
  project,
  now,
  onEdit,
  onPauseToggle,
  onRunNow,
  onDelete,
  onShare,
  shareDisabledReason,
  onClone,
  busy,
  hideActions = false,
}: {
  task: ScheduledTask;
  /** The task's resolved project; omitted when unfiled, unresolved, or redundant. */
  project?: { name: string; icon?: string | null };
  // The current wall-clock time, supplied by the parent's shared `useNow` ticker
  // so the relative next-run label ("in 3 hours") re-renders and stays fresh as
  // time passes. Passed in (not read here) to keep the row a pure function of
  // props — one ticker for the whole list, and deterministic in tests.
  now: Date;
  onEdit: (task: ScheduledTask) => void;
  onPauseToggle: (task: ScheduledTask) => void;
  onRunNow: (task: ScheduledTask) => void;
  /** Omitted, the menu has no Delete. */
  onDelete?: (task: ScheduledTask) => void;
  /** Offers Share when set: the viewer owns the task and the server can share automations. */
  onShare?: (task: ScheduledTask) => void;
  /** Shows Share disabled with this reason, e.g. while the server turns sharing off. */
  shareDisabledReason?: string;
  /** Offers Clone when set: the server can copy an automation under a new ID. */
  onClone?: (task: ScheduledTask) => void;
  busy: boolean;
  /** Drops the ⋯ and right-click menus, for a viewer who may take none of the actions. */
  hideActions?: boolean;
}) {
  const navigate = useNavigate();
  const info = useServerInfo();
  const detailPageEnabled = isFeatureEnabled(info, "automations_v2");
  const triggerMode = task.sessionMode === "continue" && isTriggerPrompt(task.prompt);
  const [menuOpen, setMenuOpen] = useState(false);
  const watcher = useFactoryWatcher();
  const failureLabelId = useId();
  const failed = task.lastRunStatus === "failed";
  const paused = task.state === "paused";
  const readOnly = isSharedWithViewer(task);
  // Subtitle: the schedule summary, plus the SERVER's next-run time when armed
  // (active tasks only — a paused task has null nextRunAt). We only format the
  // delta from the server value against the ticking `now`; we never recompute
  // WHICH instant is next on the client.
  // An event trigger runs on events; its rule is one the server keeps for older servers.
  const scheduleSummary = useMemo(
    () =>
      task.triggerConfig
        ? describeOmnigentEventTrigger(task.triggerConfig)
        : describeSchedule(task.rrule, task.timezone),
    [task.triggerConfig, task.rrule, task.timezone],
  );
  const nextRun = useMemo(() => formatNextRunAt(task.nextRunAt, now), [task.nextRunAt, now]);

  // Navigate to the task's detail page from the card BODY. The ⋯ menu (trigger
  // + portalled content) stops propagation so opening / using it never also
  // navigates. Rendered as a real <button> so keyboard (Enter/Space) and focus
  // come for free; the ⋯ trigger is a sibling, not a descendant, so there's no
  // nested-interactive-element (button-in-button) violation.
  function handleNavigate() {
    navigate(`/tasks/${task.id}`);
  }

  const body = (
    <>
      <span className="flex min-w-0 items-center gap-2">
        <span className="truncate text-[15px] font-semibold">{task.name}</span>
        {failed && (
          <span
            id={failureLabelId}
            role="img"
            aria-label="Last run failed"
            title="Last run failed"
            className="relative z-10 shrink-0 text-status-red"
            data-testid="task-failed-warning"
          >
            <TriangleAlertIcon className="size-4" aria-hidden="true" />
          </span>
        )}
        {paused && (
          <span
            data-testid="task-paused-pill"
            className="shrink-0 rounded-full bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground"
          >
            Paused
          </span>
        )}
        {project && (
          <span
            data-testid="task-project-chip"
            className="flex min-w-0 shrink items-center gap-1 rounded-full bg-muted px-1.5 py-0.5 text-[10px] font-medium text-muted-foreground"
          >
            <ProjectRowIcon icon={project.icon} className="size-3 text-[11px]" />
            <span className="truncate">{project.name}</span>
          </span>
        )}
      </span>
      <span className="truncate text-ui text-muted-foreground/80" data-testid="task-schedule-line">
        {readOnly && (
          <>
            <span data-testid="task-owner">Shared by {automationOwnerName(task)}</span>
            {" · "}
          </>
        )}
        {triggerMode && !task.triggerConfig ? "Runs when new items match" : scheduleSummary}
        {!triggerMode && !task.triggerConfig && nextRun && (
          <>
            {" · "}
            <span data-testid="task-next-run">Next run {nextRun}</span>
          </>
        )}
      </span>
    </>
  );

  const menuItemProps = {
    task,
    paused,
    triggerMode,
    readOnly,
    watcherRestricted: watcher.restricted,
    watcherCanRun: watcher.canRun,
    onOpenWatcher: () => navigate(`/tasks/${encodeURIComponent(task.id)}`),
    onEdit,
    onPauseToggle,
    onRunNow,
    onDelete,
    onShare,
    shareDisabledReason,
    onClone,
  };

  const card = (
    <div
      data-testid="scheduled-task-row"
      data-state={task.state}
      className={cn(
        // Card chrome — matching the app's card vocabulary (`rounded-xl border
        // border-border bg-card`, see InboxPage rows / the Card component): a
        // visible border, subtle card background, rounded corners, and internal
        // padding. The list container (TasksPage) stacks these with a `gap` so
        // there is vertical spacing between cards. `group relative` lets the
        // absolutely-positioned ⋯ trigger hover-reveal; `pr-12` keeps the text
        // clear of the inset button, whose `right-3` matches the card's `px-4`
        // inset so the two edges are symmetric. A subtle `hover:bg-muted/40`
        // keeps the full-card hover affordance. Paused rows are NOT dimmed — the
        // title must stay legible (AA); the "Paused" pill is the sole signal.
        "group relative flex items-center gap-3 rounded-xl border border-border bg-card py-3 pl-4 transition-colors hover:bg-muted/40",
        !hideActions && "pr-12",
      )}
    >
      {/* Stretch the body's hit area across the card while keeping the menu
          trigger above it. */}
      {detailPageEnabled ? (
        <button
          type="button"
          data-testid="task-row-open"
          onClick={handleNavigate}
          aria-label={`Open ${task.name}`}
          aria-describedby={failed ? failureLabelId : undefined}
          className="flex min-w-0 flex-1 cursor-pointer flex-col text-left after:absolute after:inset-0 after:content-['']"
        >
          {body}
        </button>
      ) : (
        <div className="flex min-w-0 flex-1 flex-col">{body}</div>
      )}

      {/* Hover-revealed ellipsis menu, mirroring the sidebar conversation-row
          action button: absolute-positioned on the right, hidden until the row
          is hovered / focused, and kept surfaced while the menu is open via
          `aria-expanded`. */}
      {!hideActions && (
        <DropdownMenu open={menuOpen} onOpenChange={setMenuOpen}>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              aria-label={`Actions for ${task.name}`}
              data-testid="task-row-menu"
              disabled={busy}
              // Sit above the body's hit area; don't bubble into card navigation.
              onClick={(e) => e.stopPropagation()}
              onPointerDown={(e) => e.stopPropagation()}
              className={cn(
                "-translate-y-1/2 absolute top-1/2 right-3 z-10 transition-opacity",
                "md:opacity-0 md:group-hover:opacity-100 md:group-has-[:focus-visible]:opacity-100",
                "md:aria-expanded:opacity-100",
              )}
            >
              <MoreHorizontalIcon className="size-4" />
            </Button>
          </DropdownMenuTrigger>
          {/* The menu content portals to the body, so a click inside it can't
            bubble to the card; guard anyway for the rare non-portalled path and
            to keep item selection from triggering navigation. */}
          <DropdownMenuContent
            align="end"
            onClick={(e) => e.stopPropagation()}
            onPointerDown={(e) => e.stopPropagation()}
          >
            <TaskMenuItems Item={DropdownMenuItem} {...menuItemProps} />
          </DropdownMenuContent>
        </DropdownMenu>
      )}
    </div>
  );

  // Right-clicking the card opens the same actions in place of the browser menu.
  if (hideActions) return card;
  return (
    <ContextMenu>
      <ContextMenuTrigger asChild disabled={busy}>
        {card}
      </ContextMenuTrigger>
      <ContextMenuContent
        className="min-w-40"
        onClick={(e) => e.stopPropagation()}
        onPointerDown={(e) => e.stopPropagation()}
      >
        <TaskMenuItems Item={ContextMenuItem} {...menuItemProps} />
      </ContextMenuContent>
    </ContextMenu>
  );
}

// Item props shared by the dropdown and context-menu item primitives.
interface TaskMenuItemProps {
  children?: ReactNode;
  variant?: "default" | "destructive";
  disabled?: boolean;
  "aria-disabled"?: boolean;
  "aria-describedby"?: string;
  className?: string;
  onSelect?: (event: Event) => void;
  "data-testid"?: string;
}

// Keep the wrapper and Item mounted while the binding loads so focus survives.
// Restricted watcher actions stay focusable so keyboard users can read why.
function TaskMenuItem({
  Item,
  reason,
  testId,
  explainOnActivation = false,
  onSelect,
  variant,
  children,
}: {
  Item: ComponentType<TaskMenuItemProps>;
  reason?: string;
  testId: string;
  explainOnActivation?: boolean;
  onSelect?: TaskMenuItemProps["onSelect"];
  variant?: TaskMenuItemProps["variant"];
  children: ReactNode;
}) {
  const [open, setOpen] = useState(false);
  const reasonId = useId();
  return (
    <Tooltip open={!!reason && open} onOpenChange={(value) => setOpen(!!reason && value)}>
      <TooltipTrigger asChild>
        <div
          onClick={
            explainOnActivation
              ? (event) => {
                  event.preventDefault();
                  setOpen(true);
                }
              : undefined
          }
        >
          <Item
            disabled={!!reason && !explainOnActivation}
            {...(explainOnActivation ? { "aria-disabled": true } : {})}
            aria-describedby={explainOnActivation && open ? reasonId : undefined}
            className={explainOnActivation ? "cursor-default opacity-50" : undefined}
            onSelect={
              explainOnActivation
                ? (event) => {
                    event.preventDefault();
                    setOpen(true);
                  }
                : onSelect
            }
            variant={reason ? undefined : variant}
            data-testid={testId}
          >
            {children}
          </Item>
        </div>
      </TooltipTrigger>
      {reason && (
        <TooltipContent id={reasonId} side="left">
          {reason}
        </TooltipContent>
      )}
    </Tooltip>
  );
}

// The action list, authored once and rendered under both the ⋯ dropdown and the
// card's right-click context menu.
function TaskMenuItems({
  Item,
  task,
  paused,
  triggerMode,
  readOnly,
  watcherRestricted,
  watcherCanRun,
  onOpenWatcher,
  onEdit,
  onPauseToggle,
  onRunNow,
  onDelete,
  onShare,
  shareDisabledReason,
  onClone,
}: {
  Item: ComponentType<TaskMenuItemProps>;
  task: ScheduledTask;
  paused: boolean;
  triggerMode: boolean;
  /** The automation is shared with the viewer, so every action is the owner's. */
  readOnly: boolean;
  watcherRestricted: boolean;
  watcherCanRun: boolean;
  onOpenWatcher: () => void;
  onEdit: (task: ScheduledTask) => void;
  onPauseToggle: (task: ScheduledTask) => void;
  onRunNow: (task: ScheduledTask) => void;
  /** Omitted, the menu has no Delete. */
  onDelete?: (task: ScheduledTask) => void;
  onShare?: (task: ScheduledTask) => void;
  shareDisabledReason?: string;
  onClone?: (task: ScheduledTask) => void;
}) {
  const { trackClick } = useOmnigentAnalytics();
  // One action: disabled with the owner-only reason on a shared automation.
  function action(
    testId: string,
    ownerOnlyReason: string,
    onSelect: () => void,
    children: ReactNode,
    variant?: TaskMenuItemProps["variant"],
  ) {
    const restricted = readOnly || (testId === "task-run-now" ? !watcherCanRun : watcherRestricted);
    return (
      <TaskMenuItem
        Item={Item}
        reason={
          restricted
            ? watcherRestricted
              ? FACTORY_WATCHER_SETTINGS_MESSAGE
              : ownerOnlyReason
            : undefined
        }
        testId={testId}
        explainOnActivation={
          watcherRestricted && ["task-edit", "task-delete", "task-pause-toggle"].includes(testId)
        }
        onSelect={onSelect}
        variant={variant}
      >
        {children}
      </TaskMenuItem>
    );
  }
  const share = (
    <>
      <ShareIcon className="size-4" />
      Share
    </>
  );
  return (
    <>
      {watcherRestricted && <Item onSelect={onOpenWatcher}>Open watcher</Item>}
      {!triggerMode &&
        action(
          "task-run-now",
          OWNER_ONLY_REASONS.runNow,
          () => {
            trackClick("tasks.scheduled.run_now", "button");
            onRunNow(task);
          },
          <>
            <PlayIcon className="size-4" />
            Run now
          </>,
        )}
      {action(
        "task-edit",
        OWNER_ONLY_REASONS.edit,
        () => {
          trackClick("tasks.scheduled.edit", "button");
          onEdit(task);
        },
        <>
          <PencilIcon className="size-4" />
          Edit
        </>,
      )}
      {readOnly || watcherRestricted ? (
        <TaskMenuItem
          Item={Item}
          reason={watcherRestricted ? FACTORY_WATCHER_SETTINGS_MESSAGE : OWNER_ONLY_REASONS.share}
          testId="task-share"
        >
          {share}
        </TaskMenuItem>
      ) : (
        onShare &&
        (shareDisabledReason ? (
          <TaskMenuItem Item={Item} reason={shareDisabledReason} testId="task-share">
            {share}
          </TaskMenuItem>
        ) : (
          <Item
            onSelect={() => {
              trackClick("tasks.scheduled.share", "button");
              onShare(task);
            }}
            data-testid="task-share"
          >
            {share}
          </Item>
        ))
      )}
      {onClone &&
        action(
          "task-clone",
          OWNER_ONLY_REASONS.clone,
          () => {
            trackClick("tasks.scheduled.clone", "button");
            onClone(task);
          },
          <>
            <CopyIcon className="size-4" />
            Clone
          </>,
        )}
      {action(
        "task-pause-toggle",
        paused ? OWNER_ONLY_REASONS.resume : OWNER_ONLY_REASONS.pause,
        () => {
          trackClick("tasks.scheduled.pause_resume", "button");
          onPauseToggle(task);
        },
        paused ? (
          <>
            <CirclePlayIcon className="size-4" />
            Resume
          </>
        ) : (
          <>
            <PauseIcon className="size-4" />
            Pause
          </>
        ),
      )}
      {onDelete &&
        action(
          "task-delete",
          OWNER_ONLY_REASONS.delete,
          () => {
            trackClick("tasks.scheduled.delete", "button");
            onDelete(task);
          },
          <>
            <Trash2Icon className="size-4" />
            Delete
          </>,
          "destructive",
        )}
    </>
  );
}

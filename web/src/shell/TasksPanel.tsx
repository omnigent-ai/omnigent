// The Tasks tab: where the session's tasks stand, one row each. Tasks are a
// plan's steps, or the agent's own task list when the session has no plan.

import {
  Fragment,
  lazy,
  Suspense,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import {
  CheckIcon,
  ChevronRightIcon,
  EllipsisIcon,
  ListChecksIcon,
  Loader2Icon,
  MessageCircleQuestionMarkIcon,
  PlayIcon,
  RotateCcwIcon,
  SquareIcon,
  WorkflowIcon,
  XIcon,
} from "lucide-react";
import { SessionActionMenuItem } from "@/components/SessionActionMenuItem";
import { FullscreenIcon } from "@/components/ai-elements/MermaidBlock";
import { RunWorkflowMenu } from "@/components/composer/RunWorkflowMenu";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { HoverCard, HoverCardContent, HoverCardTrigger } from "@/components/ui/hover-card";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { StepDescription } from "@/components/workflows/StepDescription";
import { useConversationEntryValue } from "@/hooks/useConversationEntryState";
import { useNow } from "@/hooks/useNow";
import { useSavedWorkflows } from "@/hooks/useSavedWorkflows";
import { usePlanStopping } from "@/hooks/usePlanStopping";
import { useSessionTasks } from "@/hooks/useSessionTasks";
import { pendingWorkflowQuestions } from "@/lib/blocks";
import { isFeatureEnabled } from "@/lib/capabilities";
import { markdownPreviewText } from "@/lib/markdownPreviewText";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import {
  absoluteTime,
  formatDuration,
  formatMessageTimestamp,
  relativeTime,
} from "@/lib/relativeTime";
import {
  failedUpstream,
  finishedTaskCount,
  isPlanComplete,
  isNoWorkTerminal,
  isRestart,
  planGraphRevision,
  planName,
  planTally,
  planWorkflowId,
  statusOf,
  stepStatusLabel,
  textOf,
  WAITING_FOR_YOU,
  type JournalEntry,
  type JournalPlanStep,
  type PausedLabel,
  type StepProgress,
  type StepState,
  type StepStatus,
} from "@/lib/sessionJournal";
import { messageDeepLinkParams } from "@/lib/messageDeepLink";
import { Link, useLocation, useNavigate } from "@/lib/routing";
import { readTaskActivity, taskMarkerId, taskMarkerTarget } from "@/lib/taskActivity";
import { cn } from "@/lib/utils";
import type { TaskAction } from "@/lib/workflow";
import { PlanRunButton } from "@/shell/PlanRunButton";
import { useSessionTasksActions } from "@/store/sessionTasksActions";

/** About a second of frames for a requested task's row to appear before giving up. */
const TASK_TO_SHOW_FRAMES = 60;

const NO_ENTRIES: JournalEntry[] = [];

// React Flow loads only once a plan opens on its graph.
const WorkflowGraphOverlay = lazy(() =>
  import("@/components/workflows/WorkflowStepsGraph").then((module) => ({
    default: module.WorkflowGraphOverlay,
  })),
);

export const STATE_LABELS: Record<StepState, string> = {
  waiting: "Not started",
  ready: "Ready",
  running: "Running",
  stopped: "Stopped",
  needs_input: WAITING_FOR_YOU,
  done: "Done",
  failed: "Failed",
  no_work: "No work",
  skipped: "Skipped",
};

/** What a task that hasn't started says when a task it waits on failed. */
const CANT_START = "Can't start";

export const SEGMENT_COLORS: Record<StepState, string> = {
  waiting: "bg-foreground/10",
  ready: "bg-session-active/25",
  running: "bg-session-active animate-pulse motion-reduce:animate-none",
  stopped: "bg-status-gray",
  needs_input: "bg-brand-accent",
  done: "bg-success",
  failed: "bg-destructive",
  no_work: "bg-status-gray",
  skipped: "bg-status-gray",
};

function clock(seconds: number): string {
  return new Date(seconds * 1000).toLocaleTimeString([], { hour: "numeric", minute: "2-digit" });
}

/** "3m ago", kept fresh by the shared clock. */
function Ago({ seconds }: { seconds: number }) {
  const now = useNow();
  const ago = relativeTime(seconds * 1000, now.getTime());
  return (
    <time dateTime={new Date(seconds * 1000).toISOString()} title={absoluteTime(seconds * 1000)}>
      {ago === "now" ? "just now" : `${ago} ago`}
    </time>
  );
}

/** A running step's time so far, counting up every second. */
function Elapsed({ since }: { since: number }) {
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => {
    // Twice a second, so the count turns over close to each whole second.
    const timer = window.setInterval(() => setNow(Date.now()), 500);
    return () => window.clearInterval(timer);
  }, []);
  return <>{formatDuration(now / 1000 - since)}</>;
}

/** A step's state as a small circle: numbered while it waits, filled once it ends. */
export function StepGlyph({ state, number }: { state: StepState; number?: number }) {
  const shape = "flex size-[18px] shrink-0 items-center justify-center rounded-full";
  const label = STATE_LABELS[state];
  switch (state) {
    case "running":
      return (
        <span role="img" aria-label={label} className={cn(shape, "text-session-active")}>
          <Loader2Icon
            className="size-[18px] animate-spin motion-reduce:animate-none"
            strokeWidth={2.25}
          />
        </span>
      );
    case "needs_input":
      return (
        <span role="img" aria-label={label} className={cn(shape, "text-brand-accent")}>
          <MessageCircleQuestionMarkIcon className="size-[18px]" strokeWidth={2.25} />
        </span>
      );
    case "done":
      return (
        <span role="img" aria-label={label} className={cn(shape, "bg-success/15 text-success")}>
          <CheckIcon className="size-3" strokeWidth={3} />
        </span>
      );
    case "no_work":
    case "skipped":
      return (
        <span role="img" aria-label={label} className={cn(shape, "bg-muted text-muted-foreground")}>
          <span className="size-1.5 rounded-full bg-current" />
        </span>
      );
    case "failed":
      return (
        <span
          role="img"
          aria-label={label}
          className={cn(shape, "bg-destructive/15 text-destructive")}
        >
          <XIcon className="size-3" strokeWidth={3} />
        </span>
      );
    case "stopped":
      return (
        <span
          role="img"
          aria-label={label}
          className={cn(shape, "border border-dashed border-status-gray")}
        >
          <span className="size-1.5 rounded-full bg-status-gray" />
        </span>
      );
    default:
      return (
        <span
          role="img"
          aria-label={label}
          className={cn(
            shape,
            "border text-[10px] font-medium tabular-nums",
            state === "ready"
              ? "border-session-active/60 bg-session-active/[0.08] text-session-active"
              : "border-border-strong text-muted-foreground",
          )}
        >
          {number}
        </span>
      );
  }
}

/** "Can't start · Run the tests failed", for a task held up by the failed tasks named. */
export function CantStart({ failedNames }: { failedNames: readonly string[] }) {
  return (
    <>
      <span className="font-medium">{CANT_START}</span>
      {` · ${listNames(failedNames)} failed`}
    </>
  );
}

/** A step's goal as one line of plain text, for a row or card that shows only its start. */
function goalPreview(step: JournalPlanStep): string | null {
  return step.goal && markdownPreviewText(step.goal);
}

/** @param failedNames - The failed tasks it waits on, by name, when that's why it can't start. */
function stepDetail(item: StepProgress, failedNames: readonly string[] = []): ReactNode {
  const text = item.status ? textOf(item.status) : null;
  const partsDone = item.status?.content.parts_done;
  const partsTotal = item.status?.content.parts_total;
  const waitingOn = item.status?.content.waiting_on;
  const progress =
    typeof partsDone === "number" && typeof partsTotal === "number"
      ? `${partsDone} of ${partsTotal} parts`
      : null;
  const ongoing = [progress, typeof waitingOn === "string" ? `Waiting on ${waitingOn}` : null, text]
    .filter(Boolean)
    .join(" · ");
  switch (item.state) {
    case "skipped":
      return "Skipped after no eligible work";
    case "no_work":
      return text;
    case "running":
      return ongoing || item.activeForm;
    case "waiting":
      if (failedNames.length === 0) return goalPreview(item.step);
      return <CantStart failedNames={failedNames} />;
    case "ready": {
      const goal = goalPreview(item.step);
      return (
        <>
          <span className="font-medium text-session-active">Ready</span>
          {goal && ` · ${goal}`}
        </>
      );
    }
    case "needs_input":
      // A running task becomes this while a prompt waits; its start has no text.
      return (
        <>
          <span className="font-medium text-brand-accent">{WAITING_FOR_YOU}</span>
          {` · ${text ?? "Respond in the chat"}`}
        </>
      );
    case "stopped":
      if (!item.status) return item.activeForm;
      return [stepStatusLabel("started", item.startedAt ?? item.status.created_at, false), ongoing]
        .filter(Boolean)
        .join(" · ");
    default:
      return text ?? item.activeForm;
  }
}

/** A running task's time so far, or when a finished one ended, stamped like a chat message. */
function StepMeta({ item }: { item: StepProgress }) {
  const { startedAt, status } = item;
  if (!status) return null;
  if (item.state === "done" || item.state === "failed") {
    const endedAt = status.created_at;
    return (
      <time
        dateTime={new Date(endedAt * 1000).toISOString()}
        title={
          startedAt === null
            ? absoluteTime(endedAt * 1000)
            : `${clock(startedAt)} – ${clock(endedAt)}`
        }
      >
        {formatMessageTimestamp(endedAt)}
      </time>
    );
  }
  if (
    startedAt !== null &&
    (item.state === "running" || (item.state === "needs_input" && statusOf(status) === "started"))
  ) {
    return (
      <span
        className={item.state === "running" ? "text-session-active" : undefined}
        title={`Started ${absoluteTime(startedAt * 1000)}`}
      >
        <Elapsed since={startedAt} />
      </span>
    );
  }
  return null;
}

const ENTRY_LABELS: Record<StepStatus, string> = {
  started: "Started",
  done: "Done",
  needs_input: WAITING_FOR_YOU,
  failed: "Failed",
  no_work: "No work",
};

const ENTRY_DOT_COLORS: Record<StepStatus, string> = {
  started: "bg-session-active",
  done: "bg-success",
  needs_input: "bg-brand-accent",
  failed: "bg-destructive",
  no_work: "bg-status-gray",
};

/** "A", "A and B", "A, B and C". */
function listNames(names: readonly string[]): string {
  return names.length < 2
    ? (names[0] ?? "")
    : `${names.slice(0, -1).join(", ")} and ${names.at(-1)}`;
}

/**
 * Each status a task recorded, oldest first, after what it waits on and its
 * whole goal, which its row shows only the start of. A line marks where each
 * later attempt begins.
 */
function StepHistory({
  step,
  entries,
  names,
}: {
  step: JournalPlanStep;
  entries: readonly JournalEntry[];
  names: ReadonlyMap<string, string>;
}) {
  const history = entries.flatMap((entry) => {
    const status = entry.step === step.id && entry.kind === "status" ? statusOf(entry) : null;
    return status ? [{ entry, status }] : [];
  });
  const recorded = history.map(({ entry }) => entry);
  return (
    <div className="mt-1 mb-1.5 flex flex-col gap-2 rounded-lg bg-muted/70 px-3 py-2.5 text-sm">
      {step.depends_on.length > 0 && (
        <p className="break-words text-muted-foreground">
          After{" "}
          <span className="text-foreground">
            {listNames(step.depends_on.map((id) => names.get(id) ?? id))}
          </span>
        </p>
      )}
      {step.goal && <StepDescription text={step.goal} />}
      {history.length === 0 ? (
        <p className="text-muted-foreground">Nothing recorded yet.</p>
      ) : (
        <ol className="flex flex-col gap-1" aria-label={`${step.name} history`}>
          {history.map(({ entry, status }, index) => {
            const text = textOf(entry);
            const parts =
              typeof entry.content.parts_done === "number" &&
              typeof entry.content.parts_total === "number"
                ? `${entry.content.parts_done} of ${entry.content.parts_total} parts`
                : null;
            const waiting =
              typeof entry.content.waiting_on === "string"
                ? `Waiting on ${entry.content.waiting_on}`
                : null;
            const summary = [parts, waiting, text].filter(Boolean).join(" · ");
            return (
              <Fragment key={entry.id}>
                {isRestart(entry, recorded.slice(0, index)) && (
                  <li
                    className="flex items-center gap-2 py-0.5 text-xs text-muted-foreground"
                    data-testid="tasks-history-restart"
                  >
                    <span aria-hidden className="h-px flex-1 bg-border" />
                    Restarted
                    <span aria-hidden className="h-px flex-1 bg-border" />
                  </li>
                )}
                <li className="flex items-start gap-2">
                  <span
                    aria-hidden
                    className={cn(
                      "mt-[7px] size-1.5 shrink-0 rounded-full",
                      ENTRY_DOT_COLORS[status],
                    )}
                  />
                  <span className="min-w-0 flex-1 break-words text-muted-foreground">
                    <span className="text-foreground">{ENTRY_LABELS[status]}</span>
                    {summary && ` · ${summary}`}
                  </span>
                  <time
                    className="shrink-0 tabular-nums text-muted-foreground"
                    dateTime={new Date(entry.created_at * 1000).toISOString()}
                    title={absoluteTime(entry.created_at * 1000)}
                  >
                    {clock(entry.created_at)}
                  </time>
                </li>
              </Fragment>
            );
          })}
        </ol>
      )}
    </div>
  );
}

// What a task's ⋯ menu offers: Run while it's ready, Continue once it's stopped or
// while it waits for you, Retry once it failed, Stop while it runs.
type MenuAction = TaskAction | "stop";
const MENU_ACTION_LABELS: Record<MenuAction, string> = {
  run: "Run",
  continue: "Continue",
  proceed: "Continue",
  retry: "Retry",
  stop: "Stop",
};

const TASK_ACTION_FOR_STATE: Partial<Record<StepState, TaskAction>> = {
  ready: "run",
  stopped: "continue",
  needs_input: "proceed",
  failed: "retry",
};

export interface TaskMenuAction {
  action: MenuAction;
  onSelect: () => void;
}

/**
 * A task's menu action for its state, when the viewer can take it.
 *
 * @param onTaskAction Asks the agent to run, continue or retry the task; absent when the viewer can't send.
 * @param onStop Asks the main agent to stop the workflow and its workers; absent unless work is active.
 */
export function taskMenuAction(
  item: StepProgress,
  onTaskAction: ((action: TaskAction, taskName: string) => void) | undefined,
  onStop: (() => void) | undefined,
): TaskMenuAction | undefined {
  if (item.state === "running") return onStop && { action: "stop", onSelect: onStop };
  const action = TASK_ACTION_FOR_STATE[item.state];
  if (action === undefined || !onTaskAction) return undefined;
  return { action, onSelect: () => onTaskAction(action, item.step.name) };
}

/** A task's ⋯ menu, on its row, its timeline card and its graph node: the action its state offers. */
export function TaskMenu({
  taskName,
  menuAction,
  testIdPrefix,
  className,
  onOpenChange,
}: {
  taskName: string;
  menuAction: TaskMenuAction;
  /** Prefixes the button's and the item's test IDs, e.g. `tasks-row`. */
  testIdPrefix: string;
  className: string;
  /** Also told the menu closed when it goes while open, e.g. once its task has no action. */
  onOpenChange?: (open: boolean) => void;
}) {
  const openRef = useRef(false);
  const onOpenChangeRef = useRef(onOpenChange);
  onOpenChangeRef.current = onOpenChange;
  useEffect(
    () => () => {
      if (openRef.current) onOpenChangeRef.current?.(false);
    },
    [],
  );
  return (
    <DropdownMenu
      onOpenChange={(open) => {
        openRef.current = open;
        onOpenChange?.(open);
      }}
    >
      <DropdownMenuTrigger asChild>
        <button
          type="button"
          aria-label={`Actions for ${taskName}`}
          className={className}
          data-testid={`${testIdPrefix}-menu`}
        >
          <EllipsisIcon aria-hidden className="size-4" />
        </button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end">
        <DropdownMenuItem
          data-testid={`${testIdPrefix}-${menuAction.action}`}
          onSelect={() => menuAction.onSelect()}
        >
          {menuAction.action === "stop" ? (
            <SquareIcon className="size-3.5 fill-current" />
          ) : menuAction.action === "retry" ? (
            <RotateCcwIcon className="size-4" />
          ) : (
            <PlayIcon className="size-4" />
          )}
          {MENU_ACTION_LABELS[menuAction.action]}
        </DropdownMenuItem>
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

// A task row's small icon buttons: its ⋯ menu and the chevron that opens its history.
const ROW_ICON_BUTTON =
  "mt-1.5 shrink-0 cursor-pointer rounded-md p-1 text-muted-foreground hover:bg-foreground/[0.06] hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50";

function StepRow({
  item,
  number,
  last,
  entries,
  names,
  flash,
  onShowInChat,
  menuAction,
  failedNames,
  nativeMarkerIds,
}: {
  item: StepProgress;
  number: number;
  last: boolean;
  entries: readonly JournalEntry[];
  names: ReadonlyMap<string, string>;
  /** True for a moment after a click on its progress segment or its chat marker. */
  flash: boolean;
  /** Scroll the chat to a marker, e.g. ``journal-<entry id>``. */
  onShowInChat: (markerId: string) => void;
  /** What its ⋯ menu offers: Run, Continue, Retry or Stop; absent for none. */
  menuAction?: TaskMenuAction;
  /** The failed tasks it waits on, by name, when that's why it can't start. */
  failedNames?: readonly string[];
  nativeMarkerIds: ReadonlySet<string>;
}) {
  const [open, setOpen] = useState(false);
  const detail = stepDetail(item, failedNames);
  const waiting = item.state === "waiting";
  const emphasized =
    item.state === "running" || item.state === "needs_input" || item.state === "failed";
  // A click goes to the task's marker in the chat; one that hasn't started has none.
  const target = taskMarkerTarget(item);
  const markerId = item.native && target && !nativeMarkerIds.has(target) ? null : target;
  // The agent's own tasks have no history to open.
  const hasHistory = !item.native;
  const tint = flash
    ? "bg-session-active/12"
    : item.state === "running"
      ? "bg-session-active/[0.06]"
      : item.state === "needs_input"
        ? "bg-brand-accent/[0.06]"
        : undefined;
  const rowClassName = cn(
    "grid min-w-0 flex-1 grid-cols-[18px_minmax(0,1fr)_auto] items-start gap-x-3 rounded-lg px-2 py-1.5 text-left",
    markerId &&
      "cursor-pointer hover:bg-foreground/[0.04] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50",
  );
  const content = (
    <>
      <span className="pt-[3px]">
        <StepGlyph state={item.state} number={number} />
      </span>
      <span className="min-w-0">
        <span
          className={cn(
            "block break-words text-ui leading-6",
            waiting ? "text-muted-foreground" : "text-foreground",
            emphasized && "font-medium",
          )}
        >
          {item.step.name}
        </span>
        {detail && (
          <span className="mt-px line-clamp-3 block break-words text-pretty text-sm text-muted-foreground">
            {detail}
          </span>
        )}
      </span>
      <span className="pt-[3px] text-sm tabular-nums text-muted-foreground">
        <StepMeta item={item} />
      </span>
    </>
  );
  return (
    <li
      className="relative"
      data-testid="tasks-row"
      data-state={item.state}
      data-step-id={item.step.id}
      data-flash={flash || undefined}
    >
      {!last && (
        <span
          aria-hidden
          className="absolute top-[31px] -bottom-[5px] left-[16.5px] w-px bg-border"
        />
      )}
      <div className={cn("flex items-start rounded-lg transition-colors duration-500", tint)}>
        {markerId ? (
          <button
            type="button"
            onClick={() => onShowInChat(markerId)}
            className={rowClassName}
            title="Show in the chat"
            data-testid="tasks-row-show-in-chat"
          >
            {content}
          </button>
        ) : (
          <div className={rowClassName}>{content}</div>
        )}
        {menuAction && (
          <TaskMenu
            taskName={item.step.name}
            menuAction={menuAction}
            testIdPrefix="tasks-row"
            className={cn(ROW_ICON_BUTTON, !hasHistory && "mr-1")}
          />
        )}
        {hasHistory && (
          <button
            type="button"
            aria-expanded={open}
            aria-label={`${open ? "Hide" : "Show"} ${item.step.name} history`}
            onClick={() => setOpen((value) => !value)}
            className={cn(ROW_ICON_BUTTON, "mr-1")}
            data-testid="tasks-row-history"
          >
            <ChevronRightIcon
              aria-hidden
              className={cn("size-4 transition-transform", open && "rotate-90")}
            />
          </button>
        )}
      </div>
      {open && (
        <div className="pr-2 pl-[38px]">
          <StepHistory step={item.step} entries={entries} names={names} />
        </div>
      )}
    </li>
  );
}

const STATUS_LINE_COLORS: Partial<Record<StepState, string>> = {
  ready: "text-session-active",
  running: "text-session-active",
  failed: "text-destructive",
  no_work: "text-muted-foreground",
  skipped: "text-muted-foreground",
};

/**
 * Where a task stands in a few words, e.g. "Done · 8:56 PM", "Waiting on Run the
 * tests" or "Can't start · Run the tests failed".
 */
function statusLine(
  item: StepProgress,
  pending: readonly string[],
  failedNames: readonly string[] = [],
): ReactNode {
  const { startedAt, status } = item;
  const ended = status ? formatMessageTimestamp(status.created_at) : null;
  switch (item.state) {
    case "waiting":
      if (failedNames.length > 0) return `${CANT_START} · ${listNames(failedNames)} failed`;
      return pending.length > 0 ? `Waiting on ${listNames(pending)}` : "Not started";
    case "ready":
      return "Ready to start";
    case "running":
      if (typeof status?.content.waiting_on === "string")
        return `Waiting on ${status.content.waiting_on}${typeof status.content.parts_done === "number" && typeof status.content.parts_total === "number" ? ` · ${status.content.parts_done} of ${status.content.parts_total} parts` : ""}`;
      if (
        typeof status?.content.parts_done === "number" &&
        typeof status.content.parts_total === "number"
      )
        return `Running · ${status.content.parts_done} of ${status.content.parts_total} parts`;
      return startedAt === null ? (
        "Running"
      ) : (
        <>
          Running · <Elapsed since={startedAt} />
        </>
      );
    case "stopped":
      if (typeof status?.content.waiting_on === "string")
        return `Waiting on ${status.content.waiting_on}${typeof status.content.parts_done === "number" && typeof status.content.parts_total === "number" ? ` · ${status.content.parts_done} of ${status.content.parts_total} parts` : ""}`;
      return status
        ? `Stopped · ${stepStatusLabel("started", startedAt ?? status.created_at, false).toLowerCase()}`
        : "Stopped";
    case "done":
      return ended ? `Done · ${ended}` : "Done";
    case "failed":
      return ended ? `Failed · ${ended}` : "Failed";
    case "needs_input":
      return WAITING_FOR_YOU;
    case "no_work":
      return "No work";
    case "skipped":
      return "Skipped";
  }
}

/**
 * What a task's hover card says: which task it is, where it stands, and its
 * newest result or the start of its goal.
 *
 * @param pending - The tasks it waits on that aren't done, by name.
 * @param failedNames - The failed tasks it waits on, by name, when that's why it can't start.
 * @param full - Show the whole goal as Markdown, below a result too, for a graph node whose box
 *   cuts both short.
 * @param menu - Its ⋯ menu, in the top corner.
 */
export function TaskCardDetails({
  item,
  number,
  total,
  pending,
  failedNames,
  full = false,
  menu,
}: {
  item: StepProgress;
  number: number;
  total: number;
  pending: readonly string[];
  failedNames: readonly string[];
  full?: boolean;
  menu?: ReactNode;
}) {
  const text = item.status ? textOf(item.status) : null;
  const detail =
    item.state === "waiting" || item.state === "ready"
      ? item.step.goal
      : (stepDetail(item) ?? text ?? item.step.goal);
  const detailIsGoal = detail === item.step.goal;
  // A cut card shows the start of its goal as plain text, if any text remains.
  const shownDetail = detailIsGoal && !full ? goalPreview(item.step) : detail;
  const goal = full && !detailIsGoal ? item.step.goal : null;
  return (
    <>
      <span className="flex w-full items-center justify-between gap-3">
        <span className="text-muted-foreground">
          Task {number} of {total}
        </span>
        {menu}
      </span>
      <span className="font-medium">{item.step.name}</span>
      <span className="flex items-center gap-1.5">
        <StepGlyph state={item.state} number={number} />
        <span className={STATUS_LINE_COLORS[item.state]}>
          {statusLine(item, pending, failedNames)}
        </span>
      </span>
      {shownDetail &&
        (full && detailIsGoal && typeof shownDetail === "string" ? (
          <StepDescription text={shownDetail} />
        ) : (
          <span className={cn("text-muted-foreground", !full && "line-clamp-3")}>
            {shownDetail}
          </span>
        ))}
      {goal && (
        <>
          <span className="text-muted-foreground">Goal</span>
          <StepDescription text={goal} />
        </>
      )}
    </>
  );
}

/** Past this many tasks, the strip is too crowded for dependency arcs. */
const MAX_HOVER_ARC_TASKS = 40;
/** How high a hover arc rises above the strip at most, in pixels. */
const ARC_HEIGHT = 14;

// The ⋯ button in the corner of a segment's card.
const CARD_MENU_BUTTON =
  "-my-1 -mr-1.5 shrink-0 cursor-pointer rounded-md p-1 text-muted-foreground hover:bg-foreground/[0.06] hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring/50";

/**
 * One segment per task; hovering one shows a card with which task it is, where
 * it stands and, given `menuActionFor`, its ⋯ menu. Hovering a plan's segment
 * draws arcs to the tasks it waits on and the tasks that wait on it.
 */
export function ProgressStrip({
  progress,
  fromPlan,
  onSelect,
  menuActionFor,
}: {
  progress: readonly StepProgress[];
  /** Whether the tasks are a plan's steps, the only tasks that say what they wait on. */
  fromPlan: boolean;
  onSelect: (stepId: string) => void;
  /** What a task's card offers in its ⋯ menu, as its row's menu does; none when absent. */
  menuActionFor?: (item: StepProgress) => TaskMenuAction | undefined;
}) {
  const names = new Map(progress.map((item) => [item.step.id, item.step.name]));
  const done = new Set(
    progress.filter((item) => item.state === "done").map((item) => item.step.id),
  );
  const blocked = failedUpstream(progress);
  const showDependencyArcs = fromPlan && progress.length <= MAX_HOVER_ARC_TASKS;
  const roomy = progress.length <= 24;
  const gap = roomy ? 6 : 4;
  const [hovered, setHovered] = useState<number | null>(null);
  const focusIndex =
    showDependencyArcs && hovered !== null && hovered < progress.length ? hovered : null;
  // The tasks the hovered one waits on, and the tasks that wait on it.
  const related = new Set<number>();
  if (focusIndex !== null) {
    const focusStep = progress[focusIndex].step;
    progress.forEach((item, index) => {
      if (
        focusStep.depends_on.includes(item.step.id) ||
        item.step.depends_on.includes(focusStep.id)
      ) {
        related.add(index);
      }
    });
  }
  const lit = (index: number) => focusIndex === null || index === focusIndex || related.has(index);
  // A segment's width, as CSS: the strip's width less its gaps, shared out.
  const unit = `((100% - ${(progress.length - 1) * gap}px) / ${progress.length})`;
  // The task whose card shows, one at a time, and the task whose card's ⋯ menu
  // is open, which keeps that card up while the pointer is in the menu.
  const [cardStep, setCardStep] = useState<string | null>(null);
  const [menuStep, setMenuStep] = useState<string | null>(null);
  return (
    <div
      className={cn(
        "relative flex h-4 items-center",
        // A plan's strip keeps room above it for the hover arcs.
        showDependencyArcs ? "mt-px -mb-[5px]" : "-my-[5px]",
        !showDependencyArcs && (progress.length > 16 ? "gap-px" : "gap-[3px]"),
      )}
      // In pixels, so the arcs' calc() lands on each segment's center.
      style={showDependencyArcs ? { columnGap: gap } : undefined}
      data-testid="tasks-progress"
      data-links={showDependencyArcs ? "true" : undefined}
      onPointerLeave={() => setHovered(null)}
    >
      {focusIndex !== null && (
        <div
          aria-hidden
          className="pointer-events-none absolute inset-x-0 bottom-[11px]"
          style={{ height: ARC_HEIGHT }}
        >
          {[...related].map((index) => {
            const from = Math.min(index, focusIndex);
            const span = Math.abs(index - focusIndex);
            return (
              <span
                key={index}
                className="absolute bottom-0 border-x-[1.5px] border-t-[1.5px] border-muted-foreground"
                style={{
                  left: `calc(${from + 0.5} * ${unit} + ${from * gap}px)`,
                  width: `calc(${span} * (${unit} + ${gap}px))`,
                  height: Math.min(4 + span * 2, ARC_HEIGHT),
                  borderTopLeftRadius: "50% 100%",
                  borderTopRightRadius: "50% 100%",
                }}
                data-testid="tasks-progress-arc"
              />
            );
          })}
        </div>
      )}
      {progress.map((item, index) => {
        const pending = item.step.depends_on
          .filter((id) => !done.has(id))
          .map((id) => names.get(id) ?? id);
        const failedNames = (blocked.get(item.step.id) ?? []).map((id) => names.get(id) ?? id);
        const menuAction = menuActionFor?.(item);
        const stepId = item.step.id;
        return (
          <HoverCard
            key={stepId}
            open={cardStep === stepId || menuStep === stepId}
            onOpenChange={(open) =>
              setCardStep((current) => (open ? stepId : current === stepId ? null : current))
            }
            // Once one card shows, moving along the strip shows the next at once.
            openDelay={cardStep === null ? 100 : 0}
            closeDelay={100}
          >
            <HoverCardTrigger asChild>
              <button
                type="button"
                aria-label={`Task ${index + 1}, ${item.step.name}: ${failedNames.length > 0 ? CANT_START : STATE_LABELS[item.state]}`}
                onClick={() => onSelect(item.step.id)}
                onPointerEnter={() => setHovered(index)}
                onFocus={() => setHovered(index)}
                onBlur={() => setHovered(null)}
                className="group relative flex h-full min-w-0 flex-1 cursor-pointer items-center focus-visible:outline-none"
                data-testid="tasks-progress-segment"
                data-dimmed={!lit(index) || undefined}
              >
                <span
                  className={cn(
                    "h-1.5 w-full rounded-full transition-[height,opacity] duration-150 group-hover:h-2 group-focus-visible:h-2 group-focus-visible:ring-2 group-focus-visible:ring-ring/50",
                    SEGMENT_COLORS[item.state],
                    !lit(index) && "animate-none opacity-30",
                  )}
                />
              </button>
            </HoverCardTrigger>
            <HoverCardContent
              side="bottom"
              sideOffset={8}
              // break-words would let a long path or command set the text's width past the card.
              className="flex w-fit max-w-72 flex-col items-start gap-1 wrap-anywhere px-3 py-2 text-sm"
              data-testid="tasks-progress-card"
            >
              <TaskCardDetails
                item={item}
                number={index + 1}
                total={progress.length}
                pending={pending}
                failedNames={failedNames}
                menu={
                  menuAction && (
                    <TaskMenu
                      taskName={item.step.name}
                      menuAction={menuAction}
                      testIdPrefix="tasks-progress"
                      className={CARD_MENU_BUTTON}
                      onOpenChange={(open) => {
                        setMenuStep(open ? stepId : null);
                        // Picking an action, or closing the menu, puts the card away too.
                        if (!open) setCardStep(null);
                      }}
                    />
                  )
                }
              />
            </HoverCardContent>
          </HoverCard>
        );
      })}
    </div>
  );
}

/**
 * Marks a plan that runs a saved workflow, or was saved as one, with the
 * workflow's name on hover. With the Workflows page on, it opens the
 * workflow's page.
 */
function WorkflowChip({ workflowId }: { workflowId: string }) {
  const { workflows } = useSavedWorkflows();
  const name = workflows.find((workflow) => workflow.id === workflowId)?.name;
  const linked = isFeatureEnabled(useServerInfo(), "workflows");
  const className = "h-5 gap-1 px-1.5 text-xs font-normal text-muted-foreground";
  const label = (
    <>
      <WorkflowIcon className="size-3" />
      Workflow
    </>
  );
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          {linked ? (
            <Badge asChild variant="outline" className={className}>
              <Link
                to={`/workflows/${encodeURIComponent(workflowId)}`}
                componentId="tasks.plan.workflow"
                data-testid="tasks-plan-workflow"
              >
                {label}
              </Link>
            </Badge>
          ) : (
            <Badge
              variant="outline"
              className={className}
              tabIndex={0}
              data-testid="tasks-plan-workflow"
            >
              {label}
            </Badge>
          )}
        </TooltipTrigger>
        <TooltipContent>
          {name ? `Saved workflow “${name}”` : "From a saved workflow"}
        </TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

/**
 * The tasks' summary and progress strip. It stays at the top of the panel while
 * the rest scrolls, with a hairline under it once something scrolls beneath.
 */
function TasksHeader({
  plan,
  planRevision,
  workflowId,
  progress,
  paused,
  stuck,
  onSelect,
  onSaveWorkflow,
  onContinuePlan,
  menuActionFor,
  onStop,
  stopping = false,
  onOpenGraph,
}: {
  plan: JournalEntry | null;
  planRevision?: string | number;
  /** The saved workflow the plan came from, or null. */
  workflowId: string | null;
  progress: readonly StepProgress[];
  paused: PausedLabel | null;
  stuck: boolean;
  onSelect: (stepId: string) => void;
  /** Opens the composer's Save as workflow dialog; absent when the agent can't save. */
  onSaveWorkflow?: () => void;
  /** Asks the agent to continue the plan; absent when this viewer can't send. */
  onContinuePlan?: () => void;
  /** What a task's card offers in its ⋯ menu, as its row does. */
  menuActionFor: (item: StepProgress) => TaskMenuAction | undefined;
  /** Stops the agent; offered only while it works. */
  onStop?: () => void;
  /** Whether the agent is stopping after a Stop, which shows in Stop's place. */
  stopping?: boolean;
  /** Opens the plan on its graph; absent without a plan, which says what waits on what. */
  onOpenGraph?: () => void;
}) {
  const tally = planTally(progress);
  const updatedAt = Math.max(
    plan?.created_at ?? 0,
    ...progress.map((item) => item.status?.created_at ?? 0),
  );
  const extras: { state: StepState; className: string }[] = [
    { state: "needs_input" as const, className: "text-brand-accent" },
    { state: "running" as const, className: "text-session-active" },
    { state: "failed" as const, className: "text-destructive" },
  ].filter((extra) => tally[extra.state] > 0);
  const finished = finishedTaskCount(progress);
  const allDone = tally.done === progress.length;
  const name = planName(plan);
  // Save opens the composer's dialog once this menu has closed, so the dialog keeps focus.
  const saveAfterCloseRef = useRef(false);
  return (
    <header
      className={cn(
        "tasks-header sticky top-0 z-10 -mx-2 -mb-7 flex flex-col gap-2.5 px-4 pt-4 pb-3 transition-shadow",
        stuck && "shadow-[0_1px_0_var(--border)]",
      )}
      data-testid="tasks-header"
    >
      <div className="flex flex-col gap-0.5">
        {/* The tab already says Tasks, so the plan's name is the heading. */}
        {(name || updatedAt > 0) && (
          <div className="flex items-baseline justify-between gap-3">
            {name && (
              // The chip follows the name, and wraps under it when the panel is narrow.
              <div className="flex min-w-0 flex-wrap items-baseline gap-x-1.5 gap-y-1">
                <h3
                  className="line-clamp-2 min-w-0 break-words text-ui font-semibold leading-snug"
                  data-testid="tasks-plan-name"
                >
                  {name}
                </h3>
                {workflowId && <WorkflowChip workflowId={workflowId} />}
              </div>
            )}
            <span className="ml-auto flex shrink-0 items-center gap-1">
              {updatedAt > 0 && (
                <span className="text-sm text-muted-foreground">
                  Updated <Ago seconds={updatedAt} />
                </span>
              )}
              {stopping ? (
                <PlanRunButton control="stopping" size="icon-xs" className="self-center" />
              ) : onStop ? (
                <PlanRunButton
                  control="stop"
                  size="icon-xs"
                  className="self-center"
                  onClick={onStop}
                />
              ) : (
                onContinuePlan &&
                paused && (
                  <PlanRunButton
                    control="play"
                    size="icon-xs"
                    className="self-center"
                    onClick={onContinuePlan}
                  />
                )
              )}
              {onOpenGraph && (
                <Button
                  variant="ghost"
                  size="icon-xs"
                  aria-label="View the plan on the graph"
                  title="View the plan on the graph"
                  className="shrink-0 self-center text-muted-foreground"
                  data-testid="tasks-plan-graph"
                  onClick={onOpenGraph}
                >
                  <FullscreenIcon />
                </Button>
              )}
              {onSaveWorkflow && (
                <DropdownMenu>
                  <DropdownMenuTrigger asChild>
                    <Button
                      variant="ghost"
                      size="icon-xs"
                      aria-label="Plan actions"
                      className="shrink-0 self-center text-muted-foreground"
                      data-testid="tasks-plan-menu"
                    >
                      <EllipsisIcon className="size-3.5" />
                    </Button>
                  </DropdownMenuTrigger>
                  <DropdownMenuContent
                    align="end"
                    onCloseAutoFocus={(event) => {
                      if (!saveAfterCloseRef.current) return;
                      saveAfterCloseRef.current = false;
                      event.preventDefault();
                      requestAnimationFrame(() => onSaveWorkflow());
                    }}
                  >
                    <SessionActionMenuItem
                      data-testid="tasks-save-workflow"
                      disabledReason={
                        workflowId
                          ? "Already saved as a workflow. Open the workflow to edit it."
                          : undefined
                      }
                      onSelect={() => {
                        saveAfterCloseRef.current = true;
                      }}
                    >
                      <WorkflowIcon className="size-3.5" />
                      Save as workflow…
                    </SessionActionMenuItem>
                  </DropdownMenuContent>
                </DropdownMenu>
              )}
            </span>
          </div>
        )}
        {!name && <h3 className="sr-only">Tasks</h3>}
        <p className="flex flex-wrap items-baseline gap-x-1.5 text-ui leading-6">
          <span className="font-medium" data-testid="tasks-summary">
            {isNoWorkTerminal(progress, planRevision)
              ? `No work · ${tally.skipped} skipped`
              : allDone
                ? `All ${progress.length} tasks done`
                : finished === progress.length
                  ? `All ${progress.length} tasks finished`
                  : `${finished} of ${progress.length} finished`}
          </span>
          {extras.map((extra) => (
            <span key={extra.state} className="text-sm text-muted-foreground">
              ·{" "}
              <span className={cn("font-medium", extra.className)}>
                {tally[extra.state]} {STATE_LABELS[extra.state].toLowerCase()}
              </span>
            </span>
          ))}
          {paused && (
            <span className="text-sm text-muted-foreground" data-testid="tasks-paused">
              · <span className="font-medium text-foreground">{paused}</span>
            </span>
          )}
        </p>
      </div>
      <ProgressStrip
        progress={progress}
        fromPlan={plan !== null}
        onSelect={onSelect}
        menuActionFor={menuActionFor}
      />
    </header>
  );
}

function TaskList({
  progress,
  entries,
  names,
  flashStep,
  onShowInChat,
  menuActionFor,
  nativeMarkerIds,
}: {
  progress: readonly StepProgress[];
  entries: readonly JournalEntry[];
  names: ReadonlyMap<string, string>;
  flashStep: string | null;
  onShowInChat: (markerId: string) => void;
  /** What a task's ⋯ menu offers: Run, Continue, Retry or Stop; none when absent. */
  menuActionFor: (item: StepProgress) => TaskMenuAction | undefined;
  nativeMarkerIds: ReadonlySet<string>;
}) {
  const blocked = failedUpstream(progress);
  return (
    <section aria-label="Tasks">
      <ol className="flex flex-col">
        {progress.map((item, index) => (
          <StepRow
            key={item.step.id}
            item={item}
            number={index + 1}
            last={index === progress.length - 1}
            entries={entries}
            names={names}
            flash={flashStep === item.step.id}
            onShowInChat={onShowInChat}
            menuAction={menuActionFor(item)}
            nativeMarkerIds={nativeMarkerIds}
            failedNames={blocked.get(item.step.id)?.map((id) => names.get(id) ?? id)}
          />
        ))}
      </ol>
    </section>
  );
}

/**
 * The session's Tasks tab: where its tasks stand, one row each. The agent's
 * notes aren't shown.
 *
 * @param onStartWorkflow - Runs before the empty state's "run a workflow" link
 *   starts one, e.g. to close the drawer it sits in on a phone.
 */
export function TasksPanel({
  conversationId,
  active,
  onStartWorkflow,
  onShowInChat,
  renderWorkflowRuns,
}: {
  conversationId: string;
  active: boolean;
  onStartWorkflow?: () => void;
  /** Called before a task's click scrolls the chat to it, e.g. to close a phone's drawer. */
  onShowInChat?: () => void;
  /**
   * The workflow runs below the session's run of its plan's workflow, shown
   * after the tasks while the panel is active. Passed in because those rows
   * are built from this panel's parts.
   */
  renderWorkflowRuns?: (workflowId: string) => ReactNode;
}) {
  const tasks = useSessionTasks(conversationId, active);
  const { journal, plan, progress } = tasks;
  const startWorkflow = useSessionTasksActions((state) => state.startWorkflow[conversationId]);
  const saveWorkflow = useSessionTasksActions((state) => state.saveWorkflow[conversationId]);
  const taskAction = useSessionTasksActions((state) => state.taskAction[conversationId]);
  const stopWork = useSessionTasksActions((state) => state.stopWork[conversationId]);
  const stopping = usePlanStopping(conversationId, tasks.sessionWorking);
  // A run that is already stopping offers no Stop, so its stop message isn't sent twice.
  const stopActiveWork = tasks.sessionWorking && !stopping ? stopWork : undefined;
  const continuePlan = useSessionTasksActions((state) => state.continuePlan[conversationId]);
  const entries = tasks.journalSupported ? journal.entries : NO_ENTRIES;
  const workflowId = planWorkflowId(entries);
  const names = new Map(progress.map((item) => [item.step.id, item.step.name]));
  const empty = progress.length === 0;
  const showPlan = !tasks.loading && !journal.error && progress.length > 0;
  const planComplete = plan !== null && isPlanComplete(progress, planGraphRevision(entries));

  const scrollRef = useRef<HTMLDivElement>(null);
  const [stuck, setStuck] = useState(false);
  const [flashStep, setFlashStep] = useState<string | null>(null);
  const jumpToStep = useCallback((stepId: string): boolean => {
    const rows = scrollRef.current?.querySelectorAll<HTMLElement>("[data-step-id]") ?? [];
    const row = [...rows].find((element) => element.dataset.stepId === stepId);
    if (!row?.isConnected) return false;
    const reduceMotion = window.matchMedia?.("(prefers-reduced-motion: reduce)").matches;
    row.scrollIntoView({ block: "center", behavior: reduceMotion ? "auto" : "smooth" });
    setFlashStep(stepId);
    return true;
  }, []);
  useEffect(() => {
    if (!flashStep) return;
    const timer = window.setTimeout(() => setFlashStep(null), 1400);
    return () => window.clearTimeout(timer);
  }, [flashStep]);
  // A click on a task's chat marker asks for its row once the tab shows. The request stays
  // until a row on the page shows it: the rail may still be opening, or remount this panel.
  const taskToShow = useSessionTasksActions((state) => state.taskToShow);
  useEffect(() => {
    if (!active || !showPlan || taskToShow?.conversationId !== conversationId) return;
    let frame = 0;
    let attempts = 0;
    const attempt = () => {
      if (!jumpToStep(taskToShow.stepId) && ++attempts < TASK_TO_SHOW_FRAMES) {
        frame = requestAnimationFrame(attempt);
        return;
      }
      useSessionTasksActions.setState((state) =>
        state.taskToShow === taskToShow ? { taskToShow: null } : state,
      );
    };
    frame = requestAnimationFrame(attempt);
    return () => cancelAnimationFrame(frame);
  }, [active, showPlan, taskToShow, conversationId, jumpToStep]);
  const [graphOpen, setGraphOpen] = useState(false);
  // The panel stays mounted across sessions, so a switch closes the graph rather than hiding it.
  const [graphConversationId, setGraphConversationId] = useState(conversationId);
  if (graphConversationId !== conversationId) {
    setGraphConversationId(conversationId);
    setGraphOpen(false);
  }
  const location = useLocation();
  const navigate = useNavigate();
  const showInChat = useCallback(
    (markerId: string) => {
      // The graph covers the chat it scrolls.
      setGraphOpen(false);
      onShowInChat?.();
      const pathname = `/c/${encodeURIComponent(conversationId)}`;
      const search = messageDeepLinkParams(new URLSearchParams(location.search), markerId);
      navigate(`${pathname}?${search}`, { replace: location.pathname === pathname });
    },
    [conversationId, location.pathname, location.search, navigate, onShowInChat],
  );
  // The question each waiting task's agent waits on, by step ID. A string, so the
  // selection only changes when the questions do.
  const questionsJson = useConversationEntryValue(conversationId, (state) =>
    JSON.stringify(pendingWorkflowQuestions(state.blocks, conversationId)),
  );
  const questions = useMemo(
    () => new Map<string, string>(JSON.parse(questionsJson) as [string, string][]),
    [questionsJson],
  );
  const nativeMarkersJson = useConversationEntryValue(conversationId, (state) =>
    JSON.stringify(
      state.blocks.flatMap((block) => {
        const activity = block.type === "native_tool" ? readTaskActivity(block.data) : null;
        return activity?.kind === "task" && activity.native ? [taskMarkerId(activity)] : [];
      }),
    ),
  );
  const nativeMarkerIds = useMemo(
    () => new Set<string>(JSON.parse(nativeMarkersJson) as string[]),
    [nativeMarkersJson],
  );
  // The agent can't read a message while it waits on a task's question, so that
  // task's Continue shows the question instead.
  const menuActionFor = (item: StepProgress) => {
    const menuAction = taskMenuAction(item, taskAction, stopActiveWork);
    const questionId = item.state === "needs_input" ? questions.get(item.step.id) : undefined;
    return menuAction && questionId
      ? { ...menuAction, onSelect: () => showInChat(questionId) }
      : menuAction;
  };

  return (
    <div
      ref={scrollRef}
      className="flex min-h-0 flex-1 flex-col overflow-y-auto"
      data-testid="tasks-panel"
      onScroll={(event) => setStuck(event.currentTarget.scrollTop > 0)}
    >
      <div className={cn("flex flex-1 flex-col gap-7 px-2 pb-4", !showPlan && "pt-4")}>
        {tasks.loading ? (
          <div role="status" aria-label="Loading tasks" className="flex flex-col gap-4 px-4 pt-1">
            <span className="h-3 w-24 animate-pulse rounded-full bg-muted motion-reduce:animate-none" />
            {[64, 80, 52].map((width) => (
              <span key={width} className="flex items-start gap-3">
                <span className="size-[18px] shrink-0 animate-pulse rounded-full bg-muted motion-reduce:animate-none" />
                <span className="flex flex-1 flex-col gap-1.5 pt-0.5">
                  <span
                    className="h-3 animate-pulse rounded-full bg-muted motion-reduce:animate-none"
                    style={{ width: `${width}%` }}
                  />
                  <span className="h-2.5 w-2/5 animate-pulse rounded-full bg-muted/70 motion-reduce:animate-none" />
                </span>
              </span>
            ))}
          </div>
        ) : journal.error ? (
          <div role="alert" className="px-2 py-6 text-center text-sm text-muted-foreground">
            <p>{journal.error.message}</p>
            <Button variant="outline" size="sm" className="mt-2" onClick={journal.retry}>
              Retry
            </Button>
          </div>
        ) : empty ? (
          <div className="flex flex-1 flex-col items-center justify-center gap-1.5 px-6 text-center">
            <ListChecksIcon aria-hidden className="mb-1.5 size-6 text-muted-foreground" />
            <p className="text-ui font-medium">No tasks yet</p>
            <p className="max-w-64 text-sm text-muted-foreground">
              Tasks show up here when the agent makes a to-do list
              {startWorkflow && (
                <>
                  {" "}
                  or you{" "}
                  <RunWorkflowMenu
                    // A new one for each session, so a pending check opens nothing in the next.
                    key={conversationId}
                    className="cursor-pointer font-medium text-link hover:underline focus-visible:underline focus-visible:outline-none data-[state=open]:underline"
                    onStart={(...choice) => {
                      onStartWorkflow?.();
                      startWorkflow(...choice);
                    }}
                  >
                    run a workflow
                  </RunWorkflowMenu>
                </>
              )}
              .
            </p>
          </div>
        ) : (
          <>
            <TasksHeader
              plan={plan}
              planRevision={planGraphRevision(entries)}
              workflowId={workflowId}
              progress={progress}
              paused={tasks.paused}
              stuck={stuck}
              onSelect={jumpToStep}
              onSaveWorkflow={
                saveWorkflow && plan ? () => saveWorkflow(planName(plan) ?? "") : undefined
              }
              onContinuePlan={continuePlan && (() => continuePlan(planName(plan)))}
              menuActionFor={menuActionFor}
              onStop={planComplete ? undefined : stopActiveWork}
              stopping={!planComplete && stopping && stopWork !== undefined}
              onOpenGraph={plan ? () => setGraphOpen(true) : undefined}
            />
            <TaskList
              progress={progress}
              entries={entries}
              names={names}
              flashStep={flashStep}
              onShowInChat={showInChat}
              menuActionFor={menuActionFor}
              nativeMarkerIds={nativeMarkerIds}
            />
            {active && workflowId && renderWorkflowRuns?.(workflowId)}
            {plan && graphOpen && (
              <Suspense fallback={null}>
                <WorkflowGraphOverlay
                  title={planName(plan) ?? "Tasks"}
                  steps={progress.map((item) => item.step)}
                  progress={progress}
                  menuActionFor={menuActionFor}
                  onClose={() => setGraphOpen(false)}
                />
              </Suspense>
            )}
          </>
        )}
      </div>
    </div>
  );
}

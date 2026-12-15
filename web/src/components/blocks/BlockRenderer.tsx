// Dispatch from a `RenderItem` to the right component. Pure switch on
// `item.kind`. Compaction renders as a standalone `Bubble` in
// `ChatPage`, not as an inline render item — no case for it here.
//
// Two levels of collapsing keep a turn readable:
//
// 1. Tool-run folding: within a contiguous run of tool / native_tool
//    items, tools fold into a single summary line describing what's
//    hidden ("Read 2 files", rendered by `ToolGroupSummary`). While
//    the run is the live activity, the trailing `STREAMING_TAIL`
//    tools stay visible as individual rows so the user can watch
//    recent steps. Still-in-progress spinners, durable routing/fan-out
//    cards and messages to other sessions never fold regardless of position.
//
// 2. Turn folding: once settled, each work run collapses behind a
//    "Worked" row, sub-agent notices included. Pending elicitations,
//    routing cards, messages to other sessions, task markers, the newest
//    notices and assistant messages stay visible; opt-in `foldNarration`
//    folds narration too (Codex commentary, else all but the last message).

import type { ReactNode } from "react";
import { useContext, useEffect, useLayoutEffect, useRef, useState } from "react";
import { ChevronRightIcon } from "lucide-react";
import { LIVE_ITEM_PREFIX } from "@/lib/blocks";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { Collapsible, CollapsibleContent, CollapsibleTrigger } from "@/components/ui/collapsible";
import { ConversationScrollLockContext } from "@/components/ai-elements/conversation";
import { formatDuration } from "@/lib/relativeTime";
import type { RenderItem } from "@/lib/renderItems";
import { outboundSessionMessage } from "@/lib/sessionMessageOrigin";
import type { SessionStatus } from "@/lib/types";
import type { ActiveResponse } from "@/store/types";
import { cn } from "@/lib/utils";
import { FilePathAwareMessageResponse } from "./ChatMarkdown";
import { ElicitationCard } from "./ApprovalCard";
import { ReasoningView } from "./ReasoningView";
import { OutboundSessionMessageCard } from "./SessionMessageCard";
import { SlashCommandCard } from "./SlashCommandCard";
import { SmartRoutingCard } from "./SmartRoutingCard";
import {
  MandateProposalCard,
  isMandateProposeTool,
  mandateProposalId,
} from "./MandateProposalCard";
import { readTaskActivity, showsTaskActivity } from "@/lib/taskActivity";
import { ActivityNotice } from "./TaskActivityMessage";
import { TerminalCommandCard } from "./TerminalCommandCard";
import { ErrorBanner, PolicyDeniedBanner, RetryIndicator } from "./StatusBlocks";
import { ToolCard, ToolGroupSummary } from "./ToolCard";

// Re-exported for the existing import sites; it lives in ./ChatMarkdown so
// surfaces rendered *by* this module can use it without an import cycle.
export { FilePathAwareMessageResponse } from "./ChatMarkdown";

const STREAMING_TAIL = 3;

// How long fold eligibility must hold before the "Worked for" fold
// appears on a live bubble. Long enough to absorb transient settled
// reads (a step-wise turn's between-step idle, a stray idle before its
// revive), short enough to feel immediate at a real turn end.
const FOLD_SETTLE_DEBOUNCE_MS = 500;

// A trace whose newest item is at most this old counts as "just
// active": a page load over it may have landed inside a step-wise
// turn's between-step gap, where the snapshot reads settled although
// the turn continues. The last bubble's fold then waits
// `FOLD_RECENT_MOUNT_DEBOUNCE_MS` instead of appearing instantly, so
// the next step's running edge can cancel it — no fold flash. Genuinely
// old history still mounts folded with no delay.
const RECENT_ACTIVITY_WINDOW_S = 15;
const FOLD_RECENT_MOUNT_DEBOUNCE_MS = 3_000;

// How long a user-initiated fold expand parks the scroller's scroll
// anchoring. Covers the 200ms `turn-fold-expand` height animation (see
// index.css) with slack — anchoring would otherwise pin the answer
// below the fold and glide the growing trace off the top.
const FOLD_EXPAND_ANCHOR_HOLD_MS = 400;

interface BlockRendererProps {
  items: RenderItem[];
  sessionStatus: SessionStatus;
  onRetryError?: (item: Extract<RenderItem, { kind: "error" }>) => Promise<void>;
  /**
   * Lifecycle of the turn this bubble renders (`Bubble.lifecycle`).
   * `"streaming"` keeps work expanded; settled states can fold it.
   * When omitted, liveness falls back to `sessionStatus`.
   */
  turnLifecycle?: ActiveResponse["state"];
  /** Wall-clock seconds the turn worked (`Bubble.workedForS`). */
  workedForS?: number;
  /**
   * The turn continues in a later bubble (`Bubble.continued`). Its
   * tool work can fold even when the answer lands elsewhere.
   */
  continued?: boolean;
  /**
   * This bubble is the LAST assistant bubble in the transcript. While
   * the session is running, the last bubble never folds even when its
   * lifecycle reads settled: on a mid-turn (re)connect the client can
   * miss the edge that names the turn, misreading the live turn as
   * "completed" — folding it then made the trace collapse and reopen
   * as its tail alternated between text and tools (the codex flicker).
   * The fold forms when the session's own terminal status edge lands,
   * which is the natural moment anyway.
   */
  isLastAssistant?: boolean;
  /**
   * The session has a pending elicitation (approval/question card
   * awaiting the user). The turn is parked, not over — a reload while
   * parked can read BOTH the lifecycle and the session status as
   * settled (a step-wise turn's snapshot names the STEP id, not the
   * items' thread id) — so the last bubble's fold stays suppressed
   * until the card is answered.
   */
  hasPendingElicitation?: boolean;
  /** Server epoch seconds of the turn's newest item (`Bubble.lastActivityAtS`). */
  lastActivityAtS?: number;
  /** Whether this final bubble is still part of a visible active turn. */
  showsWorking?: boolean;
  /** Start a fold containing a mid-turn user interjection open. */
  defaultExpanded?: boolean;
  /** Opt-in: fold progress narration (see `narrationFolds`) with the work. */
  foldNarration?: boolean;
}

/** The subset of {@link BlockRendererProps} the fold decision reads. */
type FoldInputs = Pick<
  BlockRendererProps,
  | "items"
  | "sessionStatus"
  | "turnLifecycle"
  | "continued"
  | "isLastAssistant"
  | "hasPendingElicitation"
  | "showsWorking"
  | "defaultExpanded"
  | "foldNarration"
> & {
  /** The server's workflows feature, which plan-task markers need to show. */
  workflowsEnabled?: boolean;
};

/**
 * How live a turn is, from the bubble's own lifecycle and the session's.
 *
 * `isOwnTurnLive` — streaming into THIS bubble; only this clears the
 * shown-fold latch. `possiblyLive` — the last assistant bubble while the
 * session works or parks on an elicitation MAY be the live turn even when
 * its lifecycle reads settled (a mid-turn (re)connect can miss the edge
 * that names the turn).
 */
function turnLiveness({
  sessionStatus,
  turnLifecycle,
  isLastAssistant = false,
  hasPendingElicitation = false,
  showsWorking = false,
}: Omit<FoldInputs, "items" | "continued" | "foldNarration">): {
  isOwnTurnLive: boolean;
  possiblyLive: boolean;
  isTurnLive: boolean;
} {
  const isAgentActive = sessionStatus === "running" || sessionStatus === "waiting";
  const isOwnTurnLive = turnLifecycle !== undefined ? turnLifecycle === "streaming" : isAgentActive;
  const possiblyLive =
    isLastAssistant && (showsWorking || sessionStatus === "running" || hasPendingElicitation);
  return { isOwnTurnLive, possiblyLive, isTurnLive: isOwnTurnLive || possiblyLive };
}

function isFailureItem(item: RenderItem | undefined): boolean {
  return item?.kind === "error" || item?.kind === "retry" || item?.kind === "policy_denied";
}

/**
 * Narration folds only in a turn that finished cleanly; otherwise it explains the outcome.
 * Codex labels its messages, so its commentary folds without the opt-in.
 */
function foldsNarration({
  items,
  turnLifecycle,
  foldNarration = false,
}: Pick<FoldInputs, "items" | "turnLifecycle" | "foldNarration">): boolean {
  return (
    (foldNarration || items.some(hasMessagePhase)) &&
    (turnLifecycle === undefined || turnLifecycle === "completed") &&
    // A retry that later succeeded stays in the transcript; a trailing one blocks any fold.
    !items.some((item) => item.kind === "error" || item.kind === "policy_denied")
  );
}

/** Work folds after an assistant message or in a tool-bearing continuation. */
function hasFoldableShape(
  items: RenderItem[],
  { segments, latest }: TurnPartition,
  continued = false,
): boolean {
  const lastItem = items
    .slice(0, latest?.startIndex)
    .findLast((item) => !isTrailingWrapup(item) && item.kind !== "subagent_activity");
  // A terminal failure or denial must stay visible beside the assistant text.
  if (isFailureItem(lastItem)) return false;
  return (
    !isProvisionalTrace(items) &&
    segments.some((segment) => segment.kind === "work") &&
    (segments.some((segment) => segment.kind === "text") ||
      (continued &&
        segments.some((segment) => segment.kind === "work" && segment.items.some(isToolItem))))
  );
}

/** Hide bubble actions only when settled work is its sole visible content. */
export function rendersOnlyWorkedFold(inputs: FoldInputs): boolean {
  if (inputs.defaultExpanded) return false;
  const { isOwnTurnLive, possiblyLive } = turnLiveness(inputs);
  if (isOwnTurnLive || possiblyLive) return false;
  const partition = partitionTurn(
    inputs.items,
    foldsNarration(inputs),
    inputs.continued,
    inputs.workflowsEnabled,
  );
  return (
    hasFoldableShape(inputs.items, partition, inputs.continued) &&
    partition.segments.every((segment) => segment.kind === "work") &&
    partition.latest === null
  );
}

type ToolRunFragment =
  | {
      kind: "group";
      tools: RenderItem[];
    }
  | {
      kind: "standalone";
      tool: RenderItem;
      index: number;
    };

export function BlockRenderer({
  items,
  sessionStatus,
  turnLifecycle,
  workedForS,
  continued = false,
  isLastAssistant = false,
  hasPendingElicitation = false,
  lastActivityAtS,
  showsWorking = false,
  defaultExpanded = false,
  foldNarration = false,
  onRetryError,
}: BlockRendererProps) {
  const { isOwnTurnLive, possiblyLive, isTurnLive } = turnLiveness({
    sessionStatus,
    turnLifecycle,
    isLastAssistant,
    hasPendingElicitation,
    showsWorking,
  });

  const workflowsEnabled = isFeatureEnabled(useServerInfo(), "workflows");
  // Keep each message visible even when a later tool call follows it,
  // unless the user opted into folding narration.
  const partition = partitionTurn(
    items,
    foldsNarration({ items, turnLifecycle, foldNarration }),
    continued,
    workflowsEnabled,
  );
  // Once the fold has SHOWN on a settled bubble, possibly-live no
  // longer reopens it. A scheduled wake (a /loop cron or wakeup
  // firing) flips the session to running — Working shimmer included —
  // while the settled bubble is still the last one and the new turn
  // has no items yet; without the latch that item-less gap popped the
  // fold open every iteration. Only this bubble's OWN turn going live
  // again (a revive) clears the latch and re-expands the trace.
  const foldLatchedRef = useRef(false);
  const foldEligible =
    !isOwnTurnLive &&
    // Never fold a possibly-live bubble whose fold hasn't shown yet:
    // the terminal status edge is what folds it (see possiblyLive).
    (!possiblyLive || foldLatchedRef.current) &&
    hasFoldableShape(items, partition, continued);

  // Debounce fold APPEARANCE on a live bubble: transient settled reads —
  // a step-wise turn's idle edge between steps, a stray bare idle before
  // its revive — would otherwise fold and unfold the trace. Eligibility
  // must hold for a beat before the fold shows; losing eligibility hides
  // it immediately. A bubble MOUNTED eligible (settled history) folds
  // with no delay — UNLESS it is the last bubble over a just-active
  // trace, where the page may have loaded inside a step-wise turn's
  // between-step gap: that mount waits the longer recent-mount debounce
  // so the next step's running edge can cancel the fold instead of
  // flashing it.
  const mountedOverRecentActivity =
    isLastAssistant &&
    lastActivityAtS !== undefined &&
    Date.now() / 1000 - lastActivityAtS < RECENT_ACTIVITY_WINDOW_S;
  const [showFold, setShowFold] = useState(foldEligible && !mountedOverRecentActivity);
  const debounceMsRef = useRef(
    mountedOverRecentActivity ? FOLD_RECENT_MOUNT_DEBOUNCE_MS : FOLD_SETTLE_DEBOUNCE_MS,
  );
  useEffect(() => {
    if (foldEligible === showFold) {
      // Once the fold has shown (or the mount window resolved), later
      // transitions use the ordinary settle debounce.
      if (showFold) debounceMsRef.current = FOLD_SETTLE_DEBOUNCE_MS;
      return undefined;
    }
    if (!foldEligible) {
      debounceMsRef.current = FOLD_SETTLE_DEBOUNCE_MS;
      setShowFold(false);
      return undefined;
    }
    const timer = setTimeout(() => setShowFold(true), debounceMsRef.current);
    return () => clearTimeout(timer);
  }, [foldEligible, showFold]);

  // Animate only when the fold APPEARS on an already-mounted bubble —
  // the turn settled, or its continuation landed, while the user was
  // looking. Mounting settled history shows it closed with no motion.
  const mountedRef = useRef(false);
  const foldShownRef = useRef(showFold);
  const animateCollapse = showFold && mountedRef.current && !foldShownRef.current;
  useEffect(() => {
    mountedRef.current = true;
    foldShownRef.current = showFold;
    if (isOwnTurnLive) foldLatchedRef.current = false;
    else if (showFold) foldLatchedRef.current = true;
  });

  if (showFold) {
    const rendered: ReactNode[] = [];
    const durations = workRunDurations(partition.segments, workedForS);
    for (const segment of partition.segments) {
      if (segment.kind === "text") {
        rendered.push(
          ...renderSequence(segment.items, {
            liveEdge: false,
            indexBase: segment.startIndex,
            onRetryError,
          }),
        );
        continue;
      }
      if (segment.kind === "exempt" || segment.kind === "marker") {
        rendered.push(
          renderItem(segment.item, segment.index, false, false, false, false, onRetryError),
        );
        continue;
      }
      rendered.push(
        <TurnWorkedFold
          key={`worked:${segment.startIndex}`}
          workedForS={durations.get(segment)}
          animateCollapse={animateCollapse}
          defaultOpen={defaultExpanded}
        >
          {renderSequence(segment.items, {
            liveEdge: false,
            indexBase: segment.startIndex,
            onRetryError,
          })}
        </TurnWorkedFold>,
      );
    }
    // A woken lead's output streams here, after the fold that has shown,
    // until committed work moves it into the new response's own bubble.
    if (partition.latest) {
      rendered.push(
        ...renderSequence(partition.latest.items, {
          liveEdge: isTurnLive,
          suppressReasoningDuration: showsWorking,
          indexBase: partition.latest.startIndex,
          onRetryError,
        }),
      );
    }
    return rendered;
  }

  return renderSequence(items, {
    liveEdge: isTurnLive,
    suppressReasoningDuration: showsWorking,
    onRetryError,
  });
}

/**
 * Render a flat item sequence with tool-run folding. `liveEdge` marks
 * the sequence as the live activity: the trailing tool run keeps its
 * visible `STREAMING_TAIL` and a trailing reasoning item shows the
 * streaming shimmer. `indexBase` offsets positional fallback keys so a
 * partitioned slice keys consistently with its position in the turn.
 */
function renderSequence(
  items: RenderItem[],
  { liveEdge, suppressReasoningDuration = false, indexBase = 0, onRetryError }: TurnSequenceOptions,
): ReactNode[] {
  const rendered: ReactNode[] = [];
  let previousRenderedItemWasText = false;
  const streamingRunStart = liveEdge ? findStreamingRunStart(items) : -1;
  // Reasoning is "currently streaming" iff the turn is live AND this
  // reasoning is the very last item in the bubble. Mirrors the
  // `streamingRunStart` rule for tool runs: the trailing live edge stays
  // expanded; once anything else lands after it, it collapses.
  const lastIdx = lastWorkIndex(items);
  const reasoningStreamingIdx =
    liveEdge && lastIdx >= 0 && items[lastIdx]!.kind === "reasoning" ? lastIdx : -1;

  for (let i = 0; i < items.length; i += 1) {
    const item = items[i]!;

    if (isToolItem(item)) {
      // Consume contiguous run of tool / native_tool items.
      const runStart = i;
      while (i < items.length && isToolItem(items[i]!)) i += 1;
      const run = items.slice(runStart, i);
      i -= 1; // outer loop will i += 1

      // Only the run at `streamingRunStart` (when set) keeps a visible
      // tail. Earlier runs, and any run followed by assistant
      // text/reasoning, fold entirely the same way they would when idle.
      const isStreamingRun = runStart === streamingRunStart;
      const fragments = partitionToolRun(run, isStreamingRun);

      if (isStreamingRun && fragments[0]?.kind === "group") {
        const [group, ...tail] = fragments;
        // Wrap (fold line + trailing tail) in a single MessageContent
        // child so the message column's `gap-2` only applies AROUND the
        // run, not BETWEEN its rows. The tail rows sit at the same
        // indent as the fold line — they're peers in one flat run, like
        // the terminal's step list; only the fold's expanded contents
        // are nested (inside `ToolGroupSummary`).
        rendered.push(
          <div key={`tool-group-with-tail:${indexBase + runStart}`} className="space-y-1">
            <ToolGroupSummary tools={group.tools} />
            {tail.map((fragment, idx) =>
              renderToolRunFragment(fragment, indexBase + runStart, idx),
            )}
          </div>,
        );
      } else {
        for (let idx = 0; idx < fragments.length; idx += 1) {
          rendered.push(renderToolRunFragment(fragments[idx]!, indexBase + runStart, idx));
        }
      }
      previousRenderedItemWasText = false;
      continue;
    }

    const followsText = item.kind === "text" && previousRenderedItemWasText;
    const isTextStreaming = liveEdge && i === lastIdx && item.kind === "text";
    rendered.push(
      renderItem(
        item,
        indexBase + i,
        i === reasoningStreamingIdx,
        isTextStreaming,
        suppressReasoningDuration,
        followsText,
        onRetryError,
      ),
    );
    previousRenderedItemWasText = item.kind === "text";
  }

  return rendered;
}

interface TurnSequenceOptions {
  liveEdge: boolean;
  suppressReasoningDuration?: boolean;
  indexBase?: number;
  onRetryError?: BlockRendererProps["onRetryError"];
}

interface TurnPartition {
  segments: TurnSegment[];
  /** The turn's latest news, shown after the fold (see `latestNewsStart`). */
  latest: { items: RenderItem[]; startIndex: number } | null;
}

type TaskMarkerItem = Extract<RenderItem, { kind: "subagent_activity" }>;

type TurnSegment =
  | { kind: "work" | "text"; items: RenderItem[]; startIndex: number }
  | { kind: "exempt"; item: RenderItem; index: number }
  // A task marker outlines the turn: it stays in view, and the work on either side folds apart.
  | { kind: "marker"; item: TaskMarkerItem; index: number };

// A trailing `turn_diff` belongs with earlier work, after the last message.
const TRAILING_WRAPUP_TOOLS = new Set(["turn_diff"]);

/** Trailing reasoning joins earlier work so live and reloaded views agree. */
function isTrailingWrapup(item: RenderItem): boolean {
  if (item.kind === "reasoning") return true;
  return item.kind === "tool" && TRAILING_WRAPUP_TOOLS.has(item.execution.name);
}

/** A task's start or end, or a plan change, that the chat shows (sub-agent notices aren't). */
function isShownTaskMarker(item: RenderItem, workflowsEnabled: boolean): item is TaskMarkerItem {
  if (item.kind !== "subagent_activity") return false;
  const activity = readTaskActivity(item.data);
  return activity !== null && showsTaskActivity(activity, workflowsEnabled);
}

/**
 * Split work from assistant text while preserving order. Every completed
 * message stays visible unless `foldNarration` asks to fold narration.
 */
function partitionTurn(
  items: RenderItem[],
  foldNarration = false,
  continued = false,
  workflowsEnabled = false,
): TurnPartition {
  const latestStart = continued ? items.length : latestNewsStart(items);
  const settled = items.slice(0, latestStart);
  let end = settled.length;
  const wrapup: RenderItem[] = [];
  while (end > 0 && isTrailingWrapup(settled[end - 1]!)) {
    wrapup.unshift(settled[end - 1]!);
    end -= 1;
  }
  const foldsText = foldNarration ? narrationFolds(settled) : () => false;
  const built: TurnSegment[] = [];
  for (let i = 0; i < end; i += 1) {
    const item = settled[i]!;
    if (
      isPendingElicitation(item) ||
      isPersistentToolCard(item) ||
      isInProgressTool(item) ||
      isSlashCommandCard(item)
    ) {
      built.push({ kind: "exempt", item, index: i });
      continue;
    }
    if (isShownTaskMarker(item, workflowsEnabled)) {
      built.push({ kind: "marker", item, index: i });
      continue;
    }
    const kind = item.kind === "text" && !foldsText(item, i) ? "text" : "work";
    const previous = built[built.length - 1];
    if (previous?.kind === kind) previous.items.push(item);
    else built.push({ kind, items: [item], startIndex: i });
  }
  const segments = foldNoticeRuns(built);
  if (wrapup.length > 0) {
    const lastWork = segments.findLast((segment) => segment.kind === "work");
    if (lastWork?.kind === "work") lastWork.items.push(...wrapup);
    else segments.push({ kind: "work", items: wrapup, startIndex: end });
  }
  const latest =
    latestStart < items.length
      ? { items: items.slice(latestStart), startIndex: latestStart }
      : null;
  return { segments, latest };
}

/**
 * Each work run's "Worked for" seconds. Task markers split the turn's time into
 * stretches; a run alone in its stretch reads that stretch's time, from the marker
 * before it (or the turn's start) to the next (or the turn's end). Runs that share
 * a stretch can't be timed apart, so they read "Worked".
 */
function workRunDurations(
  segments: TurnSegment[],
  workedForS: number | undefined,
): Map<TurnSegment, number> {
  const durations = new Map<TurnSegment, number>();
  let runs: TurnSegment[] = [];
  let startS: number | undefined = 0;
  const endStretch = (endS: number | undefined) => {
    const [run, ...others] = runs;
    if (
      run &&
      others.length === 0 &&
      startS !== undefined &&
      endS !== undefined &&
      endS >= startS
    ) {
      durations.set(run, endS - startS);
    }
    runs = [];
    startS = endS;
  };
  for (const segment of segments) {
    if (segment.kind === "work") runs.push(segment);
    else if (segment.kind === "marker") endStretch(segment.item.turnElapsedS);
  }
  endStretch(workedForS);
  return durations;
}

/**
 * Where the turn's latest news starts: trailing sub-agent notices and the
 * uncommitted output after them, which may belong to a response not named
 * yet. It stays visible after the fold until committed output follows.
 */
function latestNewsStart(items: RenderItem[]): number {
  let start = items.length;
  while (start > 0 && isNoticeOrUncommitted(items[start - 1]!)) start -= 1;
  const notice = items.findIndex((item, i) => i >= start && item.kind === "subagent_activity");
  return notice < 0 ? items.length : notice;
}

function isNoticeOrUncommitted(item: RenderItem): boolean {
  return item.kind === "subagent_activity" || (!isFailureItem(item) && isProvisionalItem(item));
}

/**
 * A run of only notices folds with the nearest work between the same task
 * markers, earlier first. With no work there to fold into, the notices stay
 * visible where they landed.
 */
function foldNoticeRuns(segments: TurnSegment[]): TurnSegment[] {
  const isNoticeRun = (segment: TurnSegment): boolean =>
    segment.kind === "work" && segment.items.every((item) => item.kind === "subagent_activity");
  let markersSoFar = 0;
  const stretchOf = segments.map((segment) => {
    if (segment.kind === "marker") markersSoFar += 1;
    return markersSoFar;
  });
  const workRuns = segments.flatMap((segment, index) =>
    segment.kind === "work" && !isNoticeRun(segment) ? [{ segment, index }] : [],
  );
  return segments.flatMap((segment, index): TurnSegment[] => {
    if (segment.kind !== "work" || !isNoticeRun(segment)) return [segment];
    const sameStretch = workRuns.filter((run) => stretchOf[run.index] === stretchOf[index]);
    const earlier = sameStretch.findLast((run) => run.index < index)?.segment;
    const target = earlier ?? sameStretch[0]?.segment;
    if (target?.kind !== "work") {
      return segment.items.map((item, k) => ({
        kind: "exempt",
        item,
        index: segment.startIndex + k,
      }));
    }
    if (earlier) target.items.push(...segment.items);
    else target.items.unshift(...segment.items);
    return [];
  });
}

/**
 * Which messages `foldNarration` folds, decided per bubble. One with a harness
 * answer phase (Codex) folds only commentary; otherwise all but its last message.
 */
function narrationFolds(items: RenderItem[]): (item: RenderItem, index: number) => boolean {
  const hasAnswerPhase = items.some((item) => hasMessagePhase(item) && item.phase !== "commentary");
  if (hasAnswerPhase) return (item) => item.kind === "text" && item.phase === "commentary";
  // Keep the last non-blank message visible, even in a continued bubble; blank
  // text after it stays with it rather than opening a second fold.
  const answerIndex = items.findLastIndex(
    (item) => item.kind === "text" && item.text.trim() !== "",
  );
  return (_item, index) => index < answerIndex;
}

function hasMessagePhase(item: RenderItem): item is Extract<RenderItem, { kind: "text" }> {
  return item.kind === "text" && item.phase !== undefined;
}

function isPendingElicitation(item: RenderItem): boolean {
  return item.kind === "elicitation" && item.status === "pending";
}

/** A slash-command receipt is a durable record of the user's invocation. */
function isSlashCommandCard(item: RenderItem): boolean {
  return item.kind === "slash_command";
}

/**
 * Whether a bubble is made ONLY of streaming artifacts: reasoning
 * chunks (no item id until their item is finalized) and `live:` text
 * previews (replaced in place when the authoritative item lands). Such
 * a bubble is a fragment of the turn still arriving, not a finished
 * turn — but its synthetic response id never matches `activeResponse`,
 * so the walker labels it "completed" and it would otherwise fold.
 *
 * That is what made the fold flicker on codex: a reasoning burst plus a
 * narration preview folded mid-turn, then the fold vanished when the
 * preview merged into the real bubble. A genuine turn always carries at
 * least one server-assigned item id; a sub-agent notice is not turn work.
 */
function isProvisionalTrace(items: RenderItem[]): boolean {
  return items.every((item) => item.kind === "subagent_activity" || isProvisionalItem(item));
}

function isProvisionalItem(item: RenderItem): boolean {
  return item.itemId === null || item.itemId.startsWith(LIVE_ITEM_PREFIX);
}

/**
 * Disclosure for one work run between visible assistant messages.
 *
 * `animateCollapse` marks the render where the fold appeared while the
 * user was watching. The fold then MOUNTS OPEN — showing exactly the
 * trace that was already on screen — and closes on the next frame, so
 * the steps visibly fold into the summary row. Swapping straight to the
 * collapsed row instead made a tall block vanish in one frame, which
 * read as a partial page reload. Settled history mounts closed: there
 * was never an expanded trace to animate away.
 *
 * The summary row grows in over the same beat rather than being
 * inserted at full height, because inserting it jolted the bubble ~40px
 * TALLER before the collapse started — read as two separate motions.
 * Row expanding + trace shrinking nets a single monotonic shrink.
 */
function TurnWorkedFold({
  workedForS,
  animateCollapse,
  defaultOpen,
  children,
}: {
  workedForS?: number;
  animateCollapse: boolean;
  defaultOpen: boolean;
  children: ReactNode;
}) {
  const label = workedForS !== undefined ? `Worked for ${formatDuration(workedForS)}` : "Worked";
  const [open, setOpen] = useState(animateCollapse || defaultOpen);
  // Closing over the trace it replaces, the fold keeps that trace laid out as it was on
  // screen, so only its height changes; an opened fold indents it under the row.
  const [inPlace, setInPlace] = useState(animateCollapse && !defaultOpen);
  const userChangedOpenRef = useRef(false);
  useLayoutEffect(() => {
    // History hydration can identify an interjection after this fold mounted.
    // Honor that late default unless the user has already made their own choice.
    if (defaultOpen && !userChangedOpenRef.current) {
      setInPlace(false);
      setOpen(true);
    }
  }, [defaultOpen]);
  useEffect(() => {
    // Keyed to state, not the one-render prop: a re-render before the frame must not cancel it.
    if (!inPlace || !open) return;
    const frame = requestAnimationFrame(() => setOpen(false));
    return () => cancelAnimationFrame(frame);
  }, [inPlace, open]);

  // A USER-initiated expand (never the animateCollapse mount-close)
  // opens INSTANTLY — no height animation — and snaps the fold row to
  // the top of the scroller so the trace reads from its beginning. The
  // animation is what defeated the snap: it opens at height 0, so at
  // snap time the scroller has no room yet (the snap clamps at the old
  // max-scroll), and the 200ms of growth then plays out against the
  // stick-to-bottom pin (which rides the bottom on the last turn) or
  // native scroll anchoring (which pins the answer below) — either way
  // the row glides off the top and the click appears to do nothing.
  // Instant height means the first layout already has the full trace:
  // the snap lands, and there is no growth window left to fight over.
  const rowRef = useRef<HTMLDivElement | null>(null);
  const [userOpened, setUserOpened] = useState(false);
  const scrollOnOpenRef = useRef(false);
  const scrollLock = useContext(ConversationScrollLockContext);
  const handleOpenChange = (next: boolean) => {
    userChangedOpenRef.current = true;
    scrollOnOpenRef.current = next;
    setUserOpened(next);
    setInPlace(false);
    setOpen(next);
  };
  useLayoutEffect(() => {
    if (!open || !scrollOnOpenRef.current) return;
    scrollOnOpenRef.current = false;
    const row = rowRef.current;
    if (!row) return;
    // Release StickToBottom's bottom-lock first (same recipe as
    // JumpToTopButton): viewing the last turn the view is pinned, and
    // the expand's resize otherwise fires the library's scrollToBottom
    // (isAtBottom is still true from the pre-click view), overriding
    // the snap and riding the bottom — the click appears to do nothing.
    if (scrollLock) {
      scrollLock.stopScroll();
      scrollLock.state.isAtBottom = false;
      scrollLock.state.escapedFromLock = true;
    }
    const scroller = nearestScrollContainer(row);
    // Park native scroll anchoring across the expand commit. The
    // restore deliberately outlives the effect (no cleanup): the timer
    // must fire even if the fold re-renders or unmounts mid-hold.
    if (scroller) {
      scroller.style.overflowAnchor = "none";
      window.setTimeout(() => {
        scroller.style.overflowAnchor = "";
      }, FOLD_EXPAND_ANCHOR_HOLD_MS);
    }
    row.scrollIntoView?.({ block: "start" });
  }, [open, scrollLock]);

  return (
    // Named `group/turn-fold` so only this collapsible's own chevron
    // rotates (inner tool cards carry unnamed `.group` rotations that a
    // bare `group` class here would incorrectly trigger).
    <Collapsible
      key="turn-worked-fold"
      open={open}
      onOpenChange={handleOpenChange}
      className="group/turn-fold not-prose w-full"
      data-testid="turn-worked-fold"
    >
      <div
        ref={rowRef}
        className={cn("turn-fold-row", inPlace && "turn-fold-row-enter")}
        // The grown row stops clipping, so the trigger's focus ring shows.
        onAnimationEnd={(event) => {
          if (event.animationName === "turn-fold-row-in") setInPlace(false);
        }}
      >
        {/* The grow-in collapses this wrapper; the trigger's padding would floor it. */}
        <div>
          <CollapsibleTrigger className="flex cursor-pointer items-center gap-2 rounded-sm py-1 text-left text-muted-foreground text-ui outline-none transition-colors hover:text-foreground focus-visible:ring-3 focus-visible:ring-ring/50">
            <span className="shrink-0">{label}</span>
            <ChevronRightIcon className="size-2.5 shrink-0 transition-transform group-data-[state=open]/turn-fold:rotate-90" />
          </CollapsibleTrigger>
        </div>
      </div>
      {/* Height animation lives in index.css (it needs Radix's measured
          --radix-collapsible-content-height) and is disabled under
          prefers-reduced-motion. */}
      {/* Keep pt-2/pl-4 and the vertical pin inside the collapsible
          content so the spacing and guide shrink with its existing
          height animation. */}
      <CollapsibleContent
        className={cn("turn-fold-content", userOpened && "turn-fold-content-instant")}
      >
        <div className={cn("relative flex flex-col", inPlace ? "gap-1.5" : "gap-1 pt-2 pl-4")}>
          {!inPlace && (
            <span
              aria-hidden
              className="absolute top-2 bottom-0 left-1 w-px bg-border"
              data-testid="turn-worked-fold-pin-line"
            />
          )}
          {children}
        </div>
      </CollapsibleContent>
    </Collapsible>
  );
}

/** Nearest ancestor that actually scrolls vertically (overflow-y auto/scroll). */
function nearestScrollContainer(el: HTMLElement): HTMLElement | null {
  for (let p = el.parentElement; p; p = p.parentElement) {
    const overflowY = getComputedStyle(p).overflowY;
    if (overflowY === "auto" || overflowY === "scroll") return p;
  }
  return null;
}

/**
 * Split a contiguous tool run into the part that folds into the
 * collapsed summary group versus the part rendered individually.
 *
 * For the live-streaming run, the trailing `STREAMING_TAIL` tools
 * (regardless of state) stay outside the group so the user can watch
 * the most recent activity; any other run folds entirely. In-progress
 * spinners and persistent routing plan cards never fold, so a routing
 * judgement isn't swallowed mid-fan-out when later spawns push it past
 * the tail window.
 */
function partitionToolRun(run: RenderItem[], isStreamingRun: boolean): ToolRunFragment[] {
  const tailStart = isStreamingRun ? Math.max(0, run.length - STREAMING_TAIL) : run.length;
  const fragments: ToolRunFragment[] = [];
  let group: RenderItem[] = [];
  const flushGroup = () => {
    if (group.length === 0) return;
    fragments.push({ kind: "group", tools: group });
    group = [];
  };
  for (let index = 0; index < run.length; index += 1) {
    const item = run[index]!;
    if (index >= tailStart || isInProgressTool(item) || isPersistentToolCard(item)) {
      flushGroup();
      fragments.push({ kind: "standalone", tool: item, index });
    } else {
      group.push(item);
    }
  }
  flushGroup();
  return fragments;
}

function renderToolRunFragment(
  fragment: ToolRunFragment,
  runStart: number,
  fragmentIndex: number,
): ReactNode {
  if (fragment.kind === "group") {
    return (
      <ToolGroupSummary key={`tool-group:${runStart}:${fragmentIndex}`} tools={fragment.tools} />
    );
  }
  return renderItem(fragment.tool, runStart + fragment.index, false, false);
}

const ADVISE_MODELS_NAMES = new Set(["sys_advise_models", "mcp__omnigent__sys_advise_models"]);
const SESSION_SEND_NAMES = new Set(["sys_session_send", "mcp__omnigent__sys_session_send"]);

function isPersistentToolCard(item: RenderItem): boolean {
  return (
    item.kind === "tool" &&
    (ADVISE_MODELS_NAMES.has(item.execution.name) ||
      SESSION_SEND_NAMES.has(item.execution.name) ||
      outboundSessionMessage(item) !== null ||
      // A proposal waits on a person, so it never folds away with finished work.
      (isMandateProposeTool(item.execution.name) && mandateProposalId(item.output) !== null))
  );
}

function isToolItem(item: RenderItem): boolean {
  return item.kind === "tool" || item.kind === "native_tool";
}

/**
 * If the transcript ends in a contiguous tool run (trailing sub-agent
 * notices aside), return its start index: that run is the live
 * activity and should keep its streaming tail. Otherwise return -1:
 * the agent has spoken (or reasoned) after the most recent tools, so
 * they're no longer "current".
 */
function findStreamingRunStart(items: RenderItem[]): number {
  let i = lastWorkIndex(items);
  if (i < 0 || !isToolItem(items[i]!)) return -1;
  while (i > 0 && isToolItem(items[i - 1]!)) i -= 1;
  return i;
}

/** The live edge: a sub-agent notice landing after it doesn't end it. */
function lastWorkIndex(items: RenderItem[]): number {
  return items.findLastIndex((item) => item.kind !== "subagent_activity");
}

/**
 * A tool item is in-progress only when it's a `tool` (not a
 * `native_tool` — those are provider-managed and always arrive
 * completed) and its derived UI state is `input-available`.
 */
function isInProgressTool(item: RenderItem): boolean {
  return item.kind === "tool" && item.state === "input-available";
}

function renderItem(
  item: RenderItem,
  index: number,
  isReasoningStreaming: boolean,
  isTextStreaming: boolean,
  suppressReasoningDuration = false,
  followsText = false,
  onRetryError?: BlockRendererProps["onRetryError"],
): ReactNode {
  const key = keyFor(item, index);
  switch (item.kind) {
    case "text":
      return (
        <div
          key={key}
          data-testid="assistant-text-section"
          className={cn("min-w-0", followsText && "mt-2")}
        >
          <FilePathAwareMessageResponse
            className="chat-markdown text-message"
            allowWorkspaceImages
            allowShellCommands
            allowCharts
            mode={isTextStreaming || keepsStreamingMode(item) ? "streaming" : "static"}
            isStreaming={isTextStreaming}
            linkPullRequestRefs
            // Harnesses like Claude Code emit terminal-style bullets (• lines)
            // with single newlines; keep those lines from merging into a paragraph.
            breaks
          >
            {item.text}
          </FilePathAwareMessageResponse>
          {item.previewInterrupted && item.itemId?.startsWith("live:") && (
            <div
              role="status"
              aria-live="polite"
              data-testid="stream-interruption-notice"
              className="mt-1 select-none text-xs text-muted-foreground"
            >
              Live output interrupted. Full response will appear when complete.
            </div>
          )}
        </div>
      );
    case "reasoning":
      return (
        <ReasoningView
          key={key}
          text={item.text}
          isStreaming={isReasoningStreaming}
          duration={suppressReasoningDuration ? undefined : item.duration}
        />
      );
    case "tool": {
      // Intelligent routing's fan-out sizing gets a structured plan card
      // instead of the generic tool row.
      if (ADVISE_MODELS_NAMES.has(item.execution.name)) {
        return (
          <SmartRoutingCard
            key={key}
            arguments={item.execution.arguments}
            output={item.output}
            state={item.state}
          />
        );
      }
      // A proposed mandate is reviewed in place. A failed call keeps the generic row, which
      // shows its error.
      if (
        isMandateProposeTool(item.execution.name) &&
        (item.state === "input-available" || mandateProposalId(item.output) !== null)
      ) {
        return (
          <MandateProposalCard
            key={key}
            arguments={item.execution.arguments}
            output={item.output}
            state={item.state}
          />
        );
      }
      // A message to another session reads "To @recipient", once, in place of its call.
      const outbound = outboundSessionMessage(item);
      if (outbound !== null) {
        return (
          <OutboundSessionMessageCard
            key={key}
            message={outbound}
            startedAt={item.startedAt}
            duration={item.duration}
          />
        );
      }
      return (
        <ToolCard
          key={key}
          name={item.execution.name}
          arguments={item.execution.arguments}
          output={item.output}
          state={item.state}
          startedAt={item.startedAt}
          duration={item.duration}
        />
      );
    }
    case "native_tool":
      // Reuse the same tool card. Native tools are server-side
      // (provider-managed) so they're always "completed" by the
      // time we see them; render the raw provider data as input.
      return (
        <ToolCard
          key={key}
          name={item.label}
          nativeToolType={item.toolType}
          arguments={item.data}
          output={null}
          state="output-available"
        />
      );
    case "slash_command":
      return (
        <SlashCommandCard
          key={key}
          kind={item.slashKind}
          name={item.name}
          arguments={item.arguments}
          output={item.output}
        />
      );
    case "terminal_command":
      return (
        <TerminalCommandCard
          key={key}
          kind={item.terminalKind}
          input={item.input}
          stdout={item.stdout}
          stderr={item.stderr}
        />
      );
    case "error":
      return (
        <ErrorBanner
          key={key}
          itemId={item.itemId}
          message={item.message}
          source={item.source}
          code={item.code}
          title={item.title}
          cause={item.cause}
          remediation={item.remediation}
          level={item.level}
          relatedErrors={item.relatedErrors}
          onRetry={
            onRetryError
              ? (actionableError) =>
                  onRetryError(
                    actionableError.itemId === item.itemId && actionableError.code === item.code
                      ? item
                      : { kind: "error", ...actionableError },
                  )
              : undefined
          }
        />
      );
    case "policy_denied":
      return <PolicyDeniedBanner key={key} reason={item.reason} phase={item.phase} />;
    case "retry":
      return (
        <RetryIndicator
          key={key}
          source={item.source}
          attempt={item.attempt}
          maxAttempts={item.maxAttempts}
          delaySeconds={item.delaySeconds}
          toolName={item.toolName}
          errorCode={item.errorCode}
          errorMessage={item.errorMessage}
        />
      );
    case "elicitation":
      return <ElicitationCard key={key} item={item} />;
    case "subagent_activity":
      return <ActivityNotice key={key} data={item.data} />;
  }
}

// Any indent: a list item's continuation lines carry its content indent. A caret
// followed by more label text is a footnote; a bare `[^]` is an ordinary label.
const REFERENCE_DEFINITION = /^\s*\[(?!\^[^\]])(?:[^[\]\\]|\\.)+\]:/;
// A label opened on this line and still open at its end (where a backslash may end
// it), then the rest of one.
const LABEL_OPEN = /^\s*\[(?!\^[^\]])((?:[^[\]\\]|\\.)*\\?)$/;
const LABEL_REST = /^((?:[^[\]\\]|\\.)*\\?)(\]:)?/;
const LINE_ENDING = /\r\n?|\n/;
const MAX_LABEL_LENGTH = 999;
// Blockquote and list markers at any indent, so nested containers are read too.
const CONTAINER_PREFIX = /^(?:\s*(?:>|[-*+]|\d{1,9}[.)]))+/;

/**
 * Conservatively detects a reference link definition, which resolves only when
 * static mode renders the whole document. It reads past blockquote and list markers
 * and doesn't exclude code, so it can match where markdown wouldn't but shouldn't
 * miss a definition. One pass over the lines, so long or pathological text stays linear.
 */
export function mayDefineReferenceLink(text: string): boolean {
  // Length of a label left open by earlier lines, or -1.
  let openLabel = -1;
  for (const line of text.split(LINE_ENDING)) {
    const content = line.replace(CONTAINER_PREFIX, "");
    if (openLabel >= 0) {
      // A label continues over non-blank lines of label characters, up to 999 of them.
      const [matched = "", chars = "", closed] = LABEL_REST.exec(content) ?? [];
      openLabel += chars.length + 1;
      if (closed && openLabel <= MAX_LABEL_LENGTH) return true;
      const continues = matched === content && content.trim() !== "";
      openLabel = continues && openLabel <= MAX_LABEL_LENGTH ? openLabel : -1;
      if (openLabel >= 0) continue;
    }
    if (REFERENCE_DEFINITION.test(content)) return true;
    openLabel = LABEL_OPEN.exec(content)?.[1]?.length ?? -1;
  }
  return false;
}

/**
 * Streamed text stays in streaming mode once it settles: static mode renders a
 * different tree, so switching would remount every block of the reply.
 */
function keepsStreamingMode(item: Extract<RenderItem, { kind: "text" }>): boolean {
  return item.streamKey !== undefined && !mayDefineReferenceLink(item.text);
}

/**
 * Stable key for each render item. Text that streamed into this page keeps
 * its `streamKey` while its item id commits; otherwise prefer the
 * server-assigned item id, then call_id for tools (unique within a
 * response), then position for fragments that don't carry an item id yet.
 */
function keyFor(item: RenderItem, index: number): string {
  if (item.kind === "text" && item.streamKey) return item.streamKey;
  if (item.itemId) return `${item.kind}:${item.itemId}`;
  if (item.kind === "tool") return `tool:${item.execution.callId}`;
  if (item.kind === "elicitation") return `elicitation:${item.elicitationId}`;
  return `${item.kind}:${index}`;
}

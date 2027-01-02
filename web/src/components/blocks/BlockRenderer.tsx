// Dispatch from a `RenderItem` to the right component. Pure switch on
// `item.kind`. Compaction renders as a standalone `Bubble` in
// `ChatPage`, not as an inline render item — no case for it here.
//
// Two levels of collapsing keep a turn readable:
//
// 1. Tool-run folding: within a contiguous run of tool / native_tool
//    items, tools fold into a single summary line counting the calls
//    ("Read 2 files", rendered by `ToolGroupSummary`). The live
//    heading shimmers; opening it reveals every call in order. Routing
//    cards and messages to other sessions stay in the transcript.
//
// 2. Turn folding: once settled, each work run collapses behind a
//    "Worked" row, sub-agent notices included. Pending elicitations,
//    routing cards, messages to other sessions, task markers, the newest
//    notices and assistant messages stay visible; opt-in `foldNarration`
//    folds narration too (Codex commentary, else all but the last message).

import type { ReactNode, RefObject } from "react";
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { ChevronRightIcon } from "lucide-react";
import { LIVE_ITEM_PREFIX } from "@/lib/blocks";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { Collapsible, CollapsibleContent } from "@/components/ui/collapsible";
import { TraceDisclosureTrigger } from "@/components/ai-elements/TraceDisclosureTrigger";
import { formatDuration } from "@/lib/relativeTime";
import type { RenderItem } from "@/lib/renderItems";
import { outboundSessionMessage } from "@/lib/sessionMessageOrigin";
import type { SessionStatus } from "@/lib/types";
import type { ActiveResponse } from "@/store/types";
import { cn } from "@/lib/utils";
import { useFinalAnswerReveal } from "./useFinalAnswerReveal";
import { FilePathAwareMessageResponse } from "./ChatMarkdown";
import { ElicitationCard } from "./ApprovalCard";
import { ReasoningView } from "./ReasoningView";
import { OutboundSessionMessageCard } from "./SessionMessageCard";
import { SlashCommandCard } from "./SlashCommandCard";
import { SmartRoutingCard } from "./SmartRoutingCard";
import { renderFactoryFenceCard } from "./factoryFenceCards";
import { FactoryReplyItemContext, FactoryReplyTextContext } from "@/lib/factoryQuestionAnswer";
import { FenceCardContext } from "@/components/ai-elements/message";
import { readTaskActivity, showsTaskActivity } from "@/lib/taskActivity";
import { ActivityNotice } from "./TaskActivityMessage";
import { TerminalCommandCard } from "./TerminalCommandCard";
import { ErrorBanner, PolicyDeniedBanner, RetryIndicator } from "./StatusBlocks";
import { runItemKey, ToolCard, ToolGroupSummary } from "./ToolCard";
import {
  backReferencedWork,
  foldNoticeRuns,
  type TaskMarkerItem,
  type TurnSegment,
} from "./turnSegments";

// Re-exported for the existing import sites; it lives in ./ChatMarkdown so
// surfaces rendered *by* this module can use it without an import cycle.
export { FilePathAwareMessageResponse } from "./ChatMarkdown";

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
  const answerIndex = items.findLastIndex(
    (item) => item.kind !== "subagent_activity" && !isTrailingWrapup(item),
  );
  const tail = items[answerIndex];
  const answerKey = tail?.kind === "text" && tail.text.trim() ? keyFor(tail, answerIndex) : null;
  const previous = useRef<{ live: boolean; text: string | null; reveal: string | null } | null>(
    null,
  );
  // Only stage an answer first seen after live work. Never replay visible prose or hydrated history.
  const sawLive = previous.current?.live === true;
  const newAnswer = sawLive && previous.current?.text !== answerKey;
  const markedFinal = tail?.kind === "text" && tail.phase === "final_answer";
  const followsWork =
    answerKey !== null &&
    items.some((item, i) => i < answerIndex && (isToolItem(item) || item.kind === "reasoning"));
  const cleanFinish = turnLifecycle === undefined || turnLifecycle === "completed";
  const revealKey =
    answerKey !== null &&
    (newAnswer || (sawLive && markedFinal) || previous.current?.reveal === answerKey) &&
    (markedFinal || (tail?.kind === "text" && !tail.phase && tail.final && !isTurnLive)) &&
    (cleanFinish || turnLifecycle === "streaming") &&
    !defaultExpanded &&
    !continued &&
    !hasPendingElicitation &&
    followsWork &&
    !items.some(
      (item) => isFailureItem(item) || isInProgressTool(item) || isPendingElicitation(item),
    )
      ? answerKey
      : null;
  useLayoutEffect(() => {
    previous.current = { live: sawLive || isTurnLive, text: answerKey, reveal: revealKey };
  });
  const markedHandoff = markedFinal && revealKey !== null;
  const partition = partitionTurn(
    items,
    foldsNarration({
      items,
      turnLifecycle: markedHandoff ? "completed" : turnLifecycle,
      foldNarration,
    }),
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
  const [settledFold, setShowFold] = useState(foldEligible && !mountedOverRecentActivity);
  const showFold = settledFold || (markedHandoff && hasFoldableShape(items, partition));
  const debounceMsRef = useRef(
    mountedOverRecentActivity ? FOLD_RECENT_MOUNT_DEBOUNCE_MS : FOLD_SETTLE_DEBOUNCE_MS,
  );
  useEffect(() => {
    if (foldEligible === settledFold) {
      // Once the fold has shown (or the mount window resolved), later
      // transitions use the ordinary settle debounce.
      if (settledFold) debounceMsRef.current = FOLD_SETTLE_DEBOUNCE_MS;
      return undefined;
    }
    if (!foldEligible) {
      debounceMsRef.current = FOLD_SETTLE_DEBOUNCE_MS;
      setShowFold(false);
      return undefined;
    }
    const timer = setTimeout(() => setShowFold(true), debounceMsRef.current);
    return () => clearTimeout(timer);
  }, [foldEligible, settledFold]);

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

  const waiting = revealKey !== null && !showFold && foldEligible;
  const watchKey = followsWork && (sawLive || isTurnLive) && !waiting ? answerKey : null;
  const answerRef = useFinalAnswerReveal(showFold ? revealKey : null, watchKey, isTurnLive);
  const sectionKey = revealKey ?? watchKey;
  const streaming = revealKey !== null && tail?.kind === "text" && !tail.final && isTurnLive;
  const answerReveal = sectionKey
    ? { key: sectionKey, ref: answerRef, waiting, streaming }
    : undefined;

  if (showFold) {
    const rendered: ReactNode[] = [];
    const durations = workRunDurations(partition.segments, workedForS);
    // A finished message that points back ("printed above") opens the run before it.
    const referenced = backReferencedWork(partition.segments);
    for (const segment of partition.segments) {
      if (segment.kind === "text") {
        rendered.push(
          ...renderSequence(segment.items, {
            liveEdge: false,
            indexBase: segment.startIndex,
            onRetryError,
            answerReveal,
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
      const pointedTo = referenced.has(segment);
      rendered.push(
        <TurnWorkedFold
          key={`worked:${segment.startIndex}`}
          workedForS={durations.get(segment)}
          animateCollapse={animateCollapse}
          defaultOpen={defaultExpanded || pointedTo}
        >
          {renderSequence(segment.items, {
            liveEdge: false,
            indexBase: segment.startIndex,
            onRetryError,
            openTool: pointedTo ? latestOutputTool(segment.items) : undefined,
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
    answerReveal,
    liveEdge: isTurnLive,
    suppressReasoningDuration: showsWorking,
    onRetryError,
  });
}

/**
 * Render a flat item sequence with tool-run folding. `liveEdge` marks
 * the active sequence so its tool or reasoning heading can shimmer.
 * `indexBase` keeps positional fallback keys stable for partitioned slices.
 */
function renderSequence(
  items: RenderItem[],
  {
    liveEdge,
    suppressReasoningDuration = false,
    indexBase = 0,
    onRetryError,
    answerReveal,
    openTool,
  }: TurnSequenceOptions,
): ReactNode[] {
  const rendered: ReactNode[] = [];
  let previousRenderedItemWasText = false;
  const lastIdx = lastWorkIndex(items);
  const reasoningStreamingIdx =
    liveEdge && lastIdx >= 0 && items[lastIdx]!.kind === "reasoning" ? lastIdx : -1;

  for (let i = 0; i < items.length; i += 1) {
    const item = items[i]!;

    if (isToolItem(item) && !isPersistentToolCard(item)) {
      // A dispatch or routing card starts a new stretch. Keep each stretch's
      // identity as calls finish on either side of the card.
      const start = i;
      while (
        i + 1 < items.length &&
        isToolItem(items[i + 1]!) &&
        !isPersistentToolCard(items[i + 1]!)
      ) {
        i += 1;
      }
      const tools = items.slice(start, i + 1);
      rendered.push(
        <ToolGroupSummary
          key={`tool-run:${runItemKey(item, indexBase + start)}`}
          tools={tools}
          live={liveEdge && (i === lastIdx || tools.some(isInProgressTool))}
          openTool={openTool !== undefined && tools.includes(openTool) ? openTool : undefined}
        />,
      );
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
        answerReveal,
      ),
    );
    previousRenderedItemWasText = item.kind === "text";
  }

  return rendered;
}

interface TurnSequenceOptions {
  answerReveal?: {
    key: string;
    ref: RefObject<HTMLDivElement | null>;
    waiting: boolean;
    streaming: boolean;
  };
  liveEdge: boolean;
  suppressReasoningDuration?: boolean;
  indexBase?: number;
  onRetryError?: BlockRendererProps["onRetryError"];
  /** A tool call whose run and card start open. */
  openTool?: RenderItem;
}

interface TurnPartition {
  segments: TurnSegment[];
  /** The turn's latest news, shown after the fold (see `latestNewsStart`). */
  latest: { items: RenderItem[]; startIndex: number } | null;
}

// A trailing `turn_diff` belongs with earlier work, after the last message.
const TRAILING_WRAPUP_TOOLS = new Set(["turn_diff"]);

/** Trailing reasoning joins earlier work so live and reloaded views agree. */
function isTrailingWrapup(item: RenderItem): boolean {
  if (item.kind === "reasoning") return true;
  return item.kind === "tool" && TRAILING_WRAPUP_TOOLS.has(item.execution.name);
}

/** The run's latest call that printed output, which "the output above" most likely means. */
function latestOutputTool(items: RenderItem[]): RenderItem | undefined {
  return items.findLast(
    (item) => item.kind === "tool" && !isTrailingWrapup(item) && Boolean(item.output?.trim()),
  );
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
  const [compactPadding, setCompactPadding] = useState<number | null>(null);
  const headingRef = useRef<HTMLDivElement>(null);
  const traceRef = useRef<HTMLDivElement>(null);
  const userChangedOpenRef = useRef(false);
  useLayoutEffect(() => {
    if (!inPlace || !open || defaultOpen) return;
    const traceHeight = traceRef.current?.getBoundingClientRect().height ?? 0;
    const heading = headingRef.current?.firstElementChild;
    if (!heading || !traceHeight) return;
    const headingHeight = heading.getBoundingClientRect().height;
    if (headingHeight > 0 && traceHeight <= headingHeight + 1) {
      const padding = Number.parseFloat(getComputedStyle(heading).paddingTop) || 0;
      setCompactPadding(Math.max(0, padding + (traceHeight - headingHeight) / 2));
      setInPlace(false);
      setOpen(false);
    }
  }, [defaultOpen, inPlace, open]);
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

  const handleOpenChange = (next: boolean) => {
    userChangedOpenRef.current = true;
    setCompactPadding(null);
    setInPlace(false);
    setOpen(next);
  };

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
        className={cn("turn-fold-row", inPlace && "turn-fold-row-enter")}
        // The grown row stops clipping, so the trigger's focus ring shows.
        onAnimationEnd={(event) => {
          if (event.animationName === "turn-fold-row-in") setInPlace(false);
        }}
      >
        {/* The grow-in collapses this wrapper; the trigger's padding would floor it. */}
        <div ref={headingRef}>
          <TraceDisclosureTrigger
            className="mobile-touch-target flex w-fit max-w-full cursor-pointer items-center gap-1 rounded-md py-1 text-left text-muted-foreground text-ui outline-none hover:text-foreground focus-visible:ring-2 focus-visible:ring-ring motion-safe:transition-colors"
            style={compactPadding !== null && !open ? { paddingBlock: compactPadding } : undefined}
          >
            <span className="shrink-0">{label}</span>
            <ChevronRightIcon
              aria-hidden="true"
              className="size-2.5 shrink-0 group-data-[state=open]/turn-fold:rotate-90 motion-safe:transition-transform"
            />
          </TraceDisclosureTrigger>
        </div>
      </div>
      {/* Height animation lives in index.css (it needs Radix's measured
          --radix-collapsible-content-height) and is disabled under
          prefers-reduced-motion. */}
      {/* Keep pt-2/pl-4 and the vertical pin inside the collapsible
          content so the spacing and guide shrink with its existing
          height animation. */}
      {(compactPadding === null || open) && (
        <CollapsibleContent className="turn-fold-content">
          <div
            ref={traceRef}
            className={cn("relative flex flex-col", inPlace ? "gap-1.5" : "gap-1 pt-2 pl-4")}
          >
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
      )}
    </Collapsible>
  );
}

const ADVISE_MODELS_NAMES = new Set(["sys_advise_models", "mcp__omnigent__sys_advise_models"]);
const SESSION_SEND_NAMES = new Set(["sys_session_send", "mcp__omnigent__sys_session_send"]);

function isPersistentToolCard(item: RenderItem): boolean {
  return (
    item.kind === "tool" &&
    (ADVISE_MODELS_NAMES.has(item.execution.name) ||
      SESSION_SEND_NAMES.has(item.execution.name) ||
      outboundSessionMessage(item) !== null)
  );
}

function isToolItem(item: RenderItem): boolean {
  return item.kind === "tool" || item.kind === "native_tool";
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
  answerReveal?: TurnSequenceOptions["answerReveal"],
): ReactNode {
  const key = keyFor(item, index);
  switch (item.kind) {
    case "text":
      return (
        <div
          key={key}
          data-testid="assistant-text-section"
          ref={answerReveal?.key === key ? answerReveal.ref : undefined}
          data-answer-waiting={answerReveal?.key === key && answerReveal.waiting ? "" : undefined}
          data-answer-streaming={
            answerReveal?.key === key && answerReveal.streaming ? "" : undefined
          }
          className={cn("min-w-0", followsText && "mt-2")}
        >
          {/* A Factory role's reply can show a card through a fenced block. */}
          <FenceCardContext.Provider value={renderFactoryFenceCard}>
            <FactoryReplyTextContext.Provider value={item.text}>
              <FactoryReplyItemContext.Provider value={item.itemId}>
                <FilePathAwareMessageResponse
                  className="chat-markdown text-message"
                  allowWorkspaceImages
                  allowShellCommands
                  allowCharts
                  mode={isTextStreaming || keepsStreamingMode(item) ? "streaming" : "static"}
                  isStreaming={isTextStreaming}
                  linkPullRequestRefs
                  linkFactoryTicketRefs
                  // Harnesses like Claude Code emit terminal-style bullets (• lines)
                  // with single newlines; keep those lines from merging into a paragraph.
                  breaks
                >
                  {item.text}
                </FilePathAwareMessageResponse>
              </FactoryReplyItemContext.Provider>
            </FactoryReplyTextContext.Provider>
          </FenceCardContext.Provider>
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
          explicitlyCancelled={item.explicitlyCancelled}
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

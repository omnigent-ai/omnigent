import type { ApprovalSendFailure } from "./approvalSendFailure";
import type { NativePermissionDelivery } from "./nativePermissionDelivery";
// Block walker — converts a flat `AnyBlock[]` into a list of bubble
// groups for the JSX layer to map over.
//
// Walks a single flat list (the same one the store holds) and groups
// by `responseId` for bubble layout. Lifecycle for the most recent
// response comes from the store's `activeResponse` sidecar.
//
// Hides four concerns the JSX layer shouldn't touch:
//   1. Splitting the flat block list into bubble groups (user
//      message → its own bubble; assistant blocks under the same
//      `responseId` → one assistant bubble; compaction → standalone).
//   2. Grouping consecutive same-kind blocks (text runs, reasoning
//      runs) into single render-items inside an assistant bubble.
//   3. Joining `tool_group` blocks with their matching `tool_result`
//      blocks by `callId` so the tool card has its output inline.
//   4. Deriving the tool's UI status from block fields plus the
//      bubble's lifecycle (running / completed / errored / cancelled).
//
// Pure function. No React, no DOM. Tested in `renderItems.test.ts`.

import type {
  AnyBlock,
  ErrorBlock,
  MessageContentBlock,
  NativeToolBlock,
  RoutingDecisionBlock,
  ToolExecution,
  ToolResultBlock,
} from "./blocks";
import { isTerminalCommandInput, itemIdsShownBy, LIVE_ITEM_PREFIX } from "./blocks";
import { isUserInputElicitation } from "./askUserQuestion";
import {
  type RoutingDecisionExtras,
  isSessionScopedDecision,
  routingExtras,
} from "./routingDecision";
import type { AssistantMessagePhase } from "./conversationItems";
import { isSystemUserContent } from "./systemMessage";
import { readTaskActivity, repeatsTaskMarker } from "./taskActivity";
import type { AgyPermission, CodexPersistMode, FileEditRequest, RememberScope } from "./types";
import type { ActiveResponse, UploadFailure } from "@/store/types";

/**
 * UI states for a tool card. The first three line up with values in
 * `ToolUIPart["state"]` from the `ai` package and pass through to the
 * vendored `<ToolHeader>`. The fourth ("cancelled") is our own —
 * rendered by the `<ToolCard>` wrapper because the vendored type union
 * doesn't include it.
 */
export type ToolState =
  | "input-available" // running (output is null, no error)
  | "output-available" // completed (output present)
  | "output-error" // turn-level error happened during this tool
  | "cancelled" // turn was cancelled while output was still null
  | "no-output"; // turn finished (completed/incomplete) but no result was ever recorded

/** A single rendered item inside an assistant bubble. */
export interface RenderErrorDetails {
  message: string;
  source: string;
  code: string;
  level?: "error" | "info";
  title?: string;
  cause?: string;
  remediation?: string;
}

export interface RelatedRenderError extends RenderErrorDetails {
  itemId: string | null;
}

export type RenderItem =
  | {
      kind: "text";
      itemId: string | null;
      text: string;
      final: boolean;
      /** Key for text that arrived over this page's stream; it holds while the item id commits. */
      streamKey?: string;
      previewInterrupted?: boolean;
      /** Harness label for the message (Codex); `commentary` is progress narration. */
      phase?: AssistantMessagePhase;
    }
  | {
      kind: "reasoning";
      itemId: string | null;
      text: string;
      duration: number | undefined;
    }
  | {
      kind: "tool";
      itemId: string | null;
      execution: ToolExecution;
      output: string | null;
      state: ToolState;
      startedAt: number | null;
      duration: number | undefined;
    }
  | {
      kind: "native_tool";
      itemId: string | null;
      toolType: string;
      label: string;
      data: Record<string, unknown>;
    }
  | {
      kind: "subagent_activity";
      itemId: string | null;
      data: Record<string, unknown>;
      /**
       * Seconds into the turn's work when this task marker landed, on the clock
       * `Bubble.workedForS` spans, so the marker can split that duration. Only task
       * markers carry it, and only when the turn's first work shares their clock.
       */
      turnElapsedS?: number;
    }
  | {
      kind: "slash_command";
      itemId: string | null;
      /** `"skill"` for Skills, `"command"` for surfaced CLI built-ins. */
      slashKind: "skill" | "command";
      name: string;
      arguments: string;
      output: string | null;
    }
  | {
      kind: "terminal_command";
      itemId: string | null;
      terminalKind: "input" | "output";
      input: string | null;
      stdout: string | null;
      stderr: string | null;
    }
  | { kind: "policy_denied"; itemId: string | null; reason: string; phase: string }
  | ({
      kind: "error";
      itemId: string | null;
      relatedErrors?: RelatedRenderError[];
    } & RenderErrorDetails)
  | {
      kind: "retry";
      itemId: string | null;
      source: string;
      attempt: number;
      maxAttempts: number;
      delaySeconds: number;
      toolName?: string;
      errorCode?: string;
      errorMessage?: string;
    }
  | {
      kind: "elicitation";
      nativeDelivery?: NativePermissionDelivery;
      itemId: string | null;
      elicitationId: string;
      targetSessionId?: string | null;
      message: string;
      phase: string;
      policyName: string;
      contentPreview: string;
      requestedSchema: Record<string, unknown>;
      url?: string | null;
      status: "pending" | "responded";
      response: {
        action: "accept" | "decline" | "cancel" | "auto_resolved";
        content?: Record<string, unknown>;
        _meta?: Record<string, unknown>;
      } | null;
      sendFailure?: ApprovalSendFailure | null;
      askUserQuestion?: Record<string, unknown> | null;
      exitPlanMode?: Record<string, unknown> | null;
      fileEdit?: FileEditRequest | null;
      cwd?: string | null;
      codexCommand?: {
        command: string;
        cwd: string | null;
        reason: string | null;
        execPolicyAmendment: string[] | null;
        requestFingerprint?: string | null;
      } | null;
      allowAllEdits?: boolean;
      allowAutoMode?: boolean;
      permissionDirectories?: string[];
      rememberScope?: RememberScope | null;
      codexPersistModes?: CodexPersistMode[];
      agyPermission?: AgyPermission | null;
    };

/** A bubble cluster. The page maps over these. */
/** A rate-limited send still in the transcript, and what the user can do about it. */
export interface RateLimitedSend {
  /** When it goes again on its own; `null` once it's due, or once it waits for Retry. */
  resendAt: number | null;
  /** The limit refused this send itself, not only one sent before it. */
  refused: boolean;
  /** It ran out of automatic tries, or failed otherwise after one: it waits for Retry. */
  waitsForRetry: boolean;
  /** Its last try failed for a reason other than a rate limit. */
  failed: boolean;
  retry: () => void;
  remove: () => void;
}

export type Bubble =
  | {
      kind: "user";
      itemId: string;
      /** Queued input that does not yet have a persisted transcript item. */
      pending?: boolean;
      /** Pending input sent mid-turn that the agent hasn't read yet. */
      awaitingAgent?: boolean;
      /** Pending input whose send request has not been answered for a while. */
      stillSending?: boolean;
      /** Pending input the server accepted (its send request succeeded). */
      accepted?: boolean;
      /** Accepted input the server saved, and will deliver once the agent is ready. */
      waiting?: boolean;
      /** Saved startup message the server never delivered (the launch failed). */
      undelivered?: boolean;
      content: MessageContentBlock[];
      /** Shell input is literal command text, not Markdown or attachment markers. */
      shellCommand?: string;
      /** What sent the message when no human typed it, e.g. `"loop"` for a /loop run. */
      origin?: string;
      /** Human author email, when known. */
      createdBy?: string;
      /** Epoch seconds of this message, when known — server-stamped from
       *  history, client-stamped while live. Display-only. */
      createdAtS?: number;
      /**
       * Stable React key when promoted from an optimistic
       * `pendingUserMessages` entry — carries that entry's client temp
       * id so the bubble keeps the same key across the
       * optimistic→committed swap (no remount/flink).
       */
      stableKey?: string;
      /** Set when this send's upload failed before posting; its attachment offers Retry. */
      uploadFailure?: UploadFailure;
      /** Set on a send a rate limit refused: it waits to go again, or for the user's Retry. */
      rateLimited?: RateLimitedSend;
    }
  | {
      kind: "assistant";
      responseId: string;
      // Stable, sibling-unique identifier for React keying
      stableId: string;
      /** Ids of the transcript items this bubble shows; `stableId` need not be one of them. */
      itemIds?: string[];
      /** Response id of the streamed block that opened this bubble; it keys the bubble. */
      liveOpener?: string;
      lifecycle: ActiveResponse["state"];
      /** Free-form error message when `lifecycle === "failed"`. */
      error: string | null;
      items: RenderItem[];
      /**
       * Wall-clock seconds the turn spent working, when derivable —
       * labels the completed turn's "Worked for Xs" process fold.
       * Live-streamed turns span the blocks' page-relative timestamps;
       * reloaded history spans the items' server `created_at` stamps.
       */
      workedForS?: number;
      /**
       * Server epoch seconds of the turn's newest item, when known.
       * A just-active trace mounted from history may still be mid-turn
       * (a reload inside a step-wise turn's between-step gap), so the
       * fold holds briefly instead of appearing instantly.
       */
      lastActivityAtS?: number;
      /**
       * The turn's work continues in a LATER assistant bubble: this one
       * yielded mid-task (e.g. dispatching sub-agents and awaiting their
       * results), so the answer lands under a different response id. Lets
       * the renderer fold this bubble's trace even though it carries no
       * trailing answer of its own.
       */
      continued?: boolean;
      /**
       * The user spoke while this response was already producing assistant
       * items. Start the continuation's fold expanded: it can contain a direct
       * answer to that interjection followed by resumed background work, and
       * the ordinary trailing-text heuristic cannot distinguish the two.
       */
      defaultExpanded?: boolean;
      /** Freshest epoch stamp in the group (latest activity) —
       *  server-stamped from history, client-stamped while live.
       *  Display-only. */
      createdAtS?: number;
    }
  | { kind: "compaction_loading"; itemId: string; createdAtS?: number }
  | { kind: "compaction"; itemId: string }
  | { kind: "subagent_activity"; itemId: string; data: Record<string, unknown> }
  | {
      kind: "routing_decision";
      itemId: string;
      model: string;
      applied: boolean;
      rationale: string;
      agent?: string;
      /** Routing identity (harness, scope, decision id …); absent on legacy rows. */
      routing?: RoutingDecisionExtras;
    };

const TEXT_BLOCK_TYPES = new Set(["text_chunk", "text_done"]);
const REASONING_BLOCK_TYPES = new Set(["reasoning_start", "reasoning_chunk", "reasoning_block"]);

/**
 * Cross-call reuse cache for `buildBubbles`.
 *
 * Streaming appends to `blocks` once per frame; every prior bubble is
 * finalized and would otherwise be rebuilt (new objects, re-walked
 * blocks) on each append. The cache lets `buildBubbles` reuse the
 * finalized prefix *by reference* and rebuild only the active (last)
 * bubble, so the per-frame cost is O(active bubble) instead of
 * O(whole transcript). Callers hold one instance per chat surface
 * (e.g. a `useRef`) and pass it on every call; it self-heals (full
 * rebuild) whenever the new inputs aren't an append-only extension of
 * the cached ones — so a session switch, history prepend, or in-place
 * block edit is always correct, just not incremental.
 *
 * :param blocks: the `blocks` array the cached `bubbles` were built
 *     from, kept for identity + per-element reference comparison.
 * :param activeResponse: the `activeResponse` the cached `bubbles`
 *     were built with.
 * :param bubbles: the last result returned.
 * :param lastBubbleStart: block index where the last (active) bubble's
 *     group started, i.e. the only region that can change on append.
 *     ``-1`` when there were no bubbles.
 * :param lastBubbleCount: how many bubbles that region produced — 1 normally,
 *     more when a deferred routing chip widened the region back to the chip
 *     (the pair, plus any bubble rendered between them). Reuse drops exactly
 *     this many bubbles before re-walking the region.
 * :param supersededChips: block indexes the cached walk dropped as superseded
 *     create-time chips. A chip is only KNOWN superseded once the turn that
 *     repeats it arrives, which is usually after the chip's own bubble was
 *     finalized into the prefix — so the set is remembered and compared, and a
 *     disagreement over the prefix forces the one full rebuild that removes it.
 */
export interface BubbleCache {
  blocks: AnyBlock[] | null;
  activeResponse: ActiveResponse | null;
  interruptedResponseIds: readonly string[] | null;
  // Response id of the newest assistant turn while the SESSION is running,
  // or null. Drives the trailing-tool spinner for harnesses whose
  // running/idle lives in `sessionStatus` rather than a streaming
  // `activeResponse` (see `newestAssistantTurnId`). Part of the cache key: a
  // running→idle flip carries no block change, so the identity short-circuit
  // must see it move or a dangling tool would spin forever.
  liveTurnId: string | null;
  bubbles: Bubble[];
  lastBubbleStart: number;
  lastBubbleCount: number;
  supersededChips: ReadonlySet<number>;
}

const EMPTY_INTERRUPTED_RESPONSE_IDS: readonly string[] = [];

/** A fresh, empty `BubbleCache`. */
export function createBubbleCache(): BubbleCache {
  return {
    blocks: null,
    activeResponse: null,
    interruptedResponseIds: null,
    liveTurnId: null,
    bubbles: [],
    lastBubbleStart: -1,
    lastBubbleCount: 1,
    supersededChips: new Set<number>(),
  };
}

/**
 * Response id of the newest assistant turn — the turn whose trailing tool
 * phase should spin while the SESSION is running.
 *
 * claude-native's running/idle lives in `sessionStatus` (the status file
 * drives the badge; no streaming `activeResponse` is ever opened — see the
 * transcript forwarder), so its in-flight tool calls can't key their spinner
 * off `lifecycle === "streaming"` the way an in-process harness does. Instead
 * the caller passes `sessionRunning` and this names which turn is live.
 *
 * Scans back from the end: the first assistant-side block carrying a real
 * (non-anonymous) response id names that turn. A trailing user message (a
 * just-sent prompt with no assistant output yet), a compaction/routing
 * boundary, or an empty transcript yields `null` — there is no live turn.
 */
function newestAssistantTurnId(blocks: AnyBlock[]): string | null {
  for (let i = blocks.length - 1; i >= 0; i -= 1) {
    const b = blocks[i]!;
    if (
      b.type === "user_message" ||
      isTerminalCommandInput(b) ||
      b.type === "compaction" ||
      b.type === "compaction_loading" ||
      b.type === "routing_decision"
    ) {
      return null;
    }
    if (isNonRenderingBlock(b) || b.type === "tool_result" || isSubagentActivityBlock(b)) continue;
    if (isAnonymousRid(b.ctx.responseId)) continue;
    return b.ctx.responseId;
  }
  return null;
}

/**
 * Walk a flat block list and produce the bubble cluster list.
 *
 * @param blocks - the conversation's blocks in arrival order. Includes
 *   `UserMessageBlock`s (from `itemsToBlocks` history hydration or
 *   from optimistic-insert at send time), assistant-side blocks
 *   (text/reasoning/tool/native_tool/error/retry), and `CompactionBlock`s.
 *   Lifecycle markers (`response_start`, `response_end`) are skipped.
 * @param activeResponse - lifecycle of the most recently sent response,
 *   or `null` when idle / pre-send. The bubble whose `responseId`
 *   matches inherits `state` and `error`; all other bubbles are
 *   `"completed"`.
 * @param cache - optional reuse cache (see `BubbleCache`). When supplied
 *   and the call is an append-only extension of the cached one, the
 *   finalized-bubble prefix is reused by reference and only the active
 *   bubble is rebuilt. Omitted (the default) → a pure full rebuild with
 *   fresh object identities, which is what every non-streaming caller
 *   and the unit tests rely on.
 * @param interruptedResponseIds - response ids whose bubbles should remain
 *   labelled cancelled even after the active response sidecar has moved on.
 * @param sessionRunning - whether the SESSION status is running/waiting.
 *   Lets the newest turn's trailing tool phase spin for a harness whose
 *   liveness lives in `sessionStatus` rather than a streaming `activeResponse`
 *   (claude-native). Does NOT change any bubble's `lifecycle` — fork, fold,
 *   cancelled, and failed are unaffected; it only reaches the tool-state gate.
 */
export function buildBubbles(
  blocks: AnyBlock[],
  activeResponse: ActiveResponse | null,
  cache?: BubbleCache,
  interruptedResponseIds: readonly string[] = EMPTY_INTERRUPTED_RESPONSE_IDS,
  sessionRunning = false,
): Bubble[] {
  const interruptedResponses = new Set(interruptedResponseIds);
  // The newest turn spins its trailing tools only while the session runs; an
  // already-streaming `activeResponse` covers the in-process harnesses without
  // it, so this is null unless the session is running.
  const liveTurnId = sessionRunning ? newestAssistantTurnId(blocks) : null;
  // Resolved over the whole transcript before any reuse decision: a create-time
  // chip and the turn chip that repeats it verbatim are one verdict however far
  // apart they landed, and whether the pair is still visible decides whether the
  // cached prefix may be reused at all.
  const superseded = supersededRoutingChips(blocks);
  if (cache === undefined) {
    return markContinuedTurns(
      walkBubbles(
        blocks,
        activeResponse,
        interruptedResponses,
        0,
        [],
        new Map(),
        superseded,
        liveTurnId,
      ).bubbles,
      activeResponse,
    );
  }

  const sameInterruptions =
    cache.interruptedResponseIds === interruptedResponseIds ||
    (cache.interruptedResponseIds?.length === interruptedResponseIds.length &&
      cache.interruptedResponseIds.every((id, index) => id === interruptedResponseIds[index]));

  // Nothing changed since the last call — hand back the same array.
  if (
    cache.blocks === blocks &&
    cache.activeResponse === activeResponse &&
    sameInterruptions &&
    cache.liveTurnId === liveTurnId
  ) {
    return cache.bubbles;
  }

  // Try the incremental path: reuse every finalized bubble (all but the
  // last) and rebuild only from where the last cached bubble started.
  const reuse = sameInterruptions
    ? reusablePrefix(blocks, activeResponse, interruptedResponses, cache, superseded, liveTurnId)
    : null;
  if (reuse !== null) {
    const subIndexSeed = new Map<string, number>();
    for (const b of reuse.prefix) {
      if (b.kind === "assistant") {
        subIndexSeed.set(b.responseId, (subIndexSeed.get(b.responseId) ?? 0) + 1);
      }
    }
    const rest = walkBubbles(
      blocks,
      activeResponse,
      interruptedResponses,
      reuse.startBlock,
      reuse.prefix,
      subIndexSeed,
      superseded,
      liveTurnId,
    );
    cache.blocks = blocks;
    cache.activeResponse = activeResponse;
    cache.interruptedResponseIds = interruptedResponseIds;
    cache.liveTurnId = liveTurnId;
    cache.bubbles = markContinuedTurns(rest.bubbles, activeResponse);
    cache.lastBubbleStart = rest.lastBubbleStart;
    cache.lastBubbleCount = rest.lastBubbleCount;
    cache.supersededChips = superseded;
    return cache.bubbles;
  }

  // Cache miss (session switch, history prepend, in-place edit) — full rebuild.
  const full = walkBubbles(
    blocks,
    activeResponse,
    interruptedResponses,
    0,
    [],
    new Map(),
    superseded,
    liveTurnId,
  );
  cache.blocks = blocks;
  cache.activeResponse = activeResponse;
  cache.interruptedResponseIds = interruptedResponseIds;
  cache.liveTurnId = liveTurnId;
  cache.bubbles = markContinuedTurns(full.bubbles, activeResponse);
  cache.lastBubbleStart = full.lastBubbleStart;
  cache.lastBubbleCount = full.lastBubbleCount;
  cache.supersededChips = superseded;
  return cache.bubbles;
}

/**
 * Flag assistant bubbles whose turn continues in a later assistant
 * bubble, so the renderer can fold a trace that carries no answer of
 * its own.
 *
 * A turn that dispatches sub-agents must END to await their results;
 * the inbox wake then starts a NEW turn (new response id) that carries
 * the answer. That splits one logical turn across bubbles: the first
 * holds narration + tool calls and no answer, the second holds the
 * answer and no work. Neither half satisfies the fold's "did work AND
 * answered" rule on its own, so the process trace stayed expanded.
 *
 * Runtime `[System: …]` markers (the sub-agent-result wakes, timers)
 * are the await itself, not a new human turn, so scanning looks past
 * them; a real user message ends the turn and stops the scan.
 *
 * Only runs between turns. While one is arriving the transcript is
 * full of transient fragment bubbles — a streamed narration renders as
 * its own `live:` preview until its authoritative item replaces it,
 * and reasoning bursts group separately — so a codex turn that the
 * server records as ONE response can show as half a dozen bubbles that
 * appear and merge away on every delta. Marking those would fold and
 * unfold fragments continuously. Flags are also sticky: a bubble that
 * has folded never reopens because a later turn started streaming.
 *
 * Returns the same array when nothing changed; bubbles that flip are
 * REPLACED (never mutated) so `bubblesEqual` sees a difference and the
 * memoized bubble actually re-renders.
 */
function markContinuedTurns(bubbles: Bubble[], activeResponse: ActiveResponse | null): Bubble[] {
  if (activeResponse?.state === "streaming") return bubbles;
  let out: Bubble[] | null = null;
  for (let i = 0; i < bubbles.length; i += 1) {
    const bubble = bubbles[i]!;
    if (bubble.kind !== "assistant" || bubble.continued) continue;
    if (!hasAssistantContinuation(bubbles, i)) continue;
    if (out === null) out = bubbles.slice();
    out[i] = { ...bubble, continued: true };
  }
  return out ?? bubbles;
}

/**
 * Index of the last assistant bubble that actually renders content.
 *
 * "Last assistant" gates the fold suppression for the possibly-live
 * turn, so it must point at the turn's TRACE bubble. A parked
 * elicitation forms its own trailing assistant bubble whose card
 * ChatPage floats to the page bottom, leaving the bubble item-less (it
 * renders null) — counting that phantom as "last" handed the live
 * turn's trace to the fold.
 */
export function lastRenderableAssistantIndex(bubbles: readonly Bubble[]): number {
  for (let i = bubbles.length - 1; i >= 0; i -= 1) {
    const b = bubbles[i]!;
    if (b.kind === "assistant" && b.items.length > 0) return i;
  }
  return -1;
}

/**
 * Index of the last renderable assistant bubble ONLY IF it may still be
 * the session's live turn; -1 otherwise.
 *
 * A real user message after that bubble ends its turn for good — any
 * "running" status then belongs to the reply-in-flight for that newer
 * input, which has no bubble yet. Suppressing the settled bubble's
 * "Worked for" fold in that window pops it open until the new turn's
 * first item lands (seconds on native harnesses, whose items round-trip
 * through the vendor TUI). System `[System: ...]` markers don't end a
 * turn (see `hasAssistantContinuation`), so they don't clear the
 * suppression.
 */
export function liveCandidateAssistantIndex(bubbles: readonly Bubble[]): number {
  const idx = lastRenderableAssistantIndex(bubbles);
  for (let i = idx + 1; i < bubbles.length; i += 1) {
    const b = bubbles[i]!;
    if (b.kind === "user" && !isSystemUserContent(b.content)) return -1;
  }
  return idx;
}

/**
 * Whether a block's response id doesn't identify a real turn: `""`
 * (emitted before the turn was named) or a `live:` preview id. Such
 * blocks belong to the turn around them, never to a turn of their own.
 */
function isAnonymousRid(rid: string): boolean {
  return rid === "" || rid.startsWith(LIVE_ITEM_PREFIX);
}

/** Whether a block arrived over this page's live stream, not from history or as a `live:` preview. */
function arrivedLive(block: AnyBlock): boolean {
  return (
    block.ctx.clientCreatedAtS !== undefined &&
    !(block.ctx.itemId?.startsWith(LIVE_ITEM_PREFIX) ?? false)
  );
}

function errorDetails(block: ErrorBlock): RelatedRenderError {
  return {
    itemId: block.ctx.itemId,
    message: block.message,
    source: block.source,
    code: block.code,
    ...(block.level ? { level: block.level } : {}),
    ...(block.title ? { title: block.title } : {}),
    ...(block.cause ? { cause: block.cause } : {}),
    ...(block.remediation ? { remediation: block.remediation } : {}),
  };
}

/** Errors are related only when the transcript gives them the same causal identity. */
function errorsShareCausalBoundary(first: ErrorBlock, next: ErrorBlock): boolean {
  return (
    !isAnonymousRid(first.ctx.responseId) &&
    first.ctx.responseId === next.ctx.responseId &&
    first.ctx.turn === next.ctx.turn &&
    first.ctx.agent === next.ctx.agent
  );
}

/**
 * Blocks stamped a distinct response id ON PURPOSE so they render as
 * their own bubble: deny/failure sentinels aren't part of any turn's
 * work, and REQUEST-phase elicitations get a unique id precisely so
 * `isStandaloneElicitationBubble` can lift them out. A response-id change
 * into or out of one of these is a real bubble boundary, not a
 * same-turn continuation.
 */
function isStandaloneSentinelBlock(b: AnyBlock): boolean {
  return b.type === "policy_denied" || b.type === "error" || b.type === "elicitation";
}

/**
 * A card that asks the USER — a question to answer, a plan to review —
 * rather than approval to run something (see `isUserInputElicitation`).
 *
 * Such a card ends the assistant bubble it lands in and takes one of
 * its own, so it renders where the answer belongs: outside the "Worked
 * for" fold, with the work that follows the answer folding under a new
 * one. Grouped with the turn it would collapse into the trace as if it
 * were the agent's own step, hiding what the user said.
 */
function isUserInputElicitationBlock(b: AnyBlock): boolean {
  return b.type === "elicitation" && isUserInputElicitation(b);
}

/** Whether a later assistant bubble continues the turn started at `from`. */
function hasAssistantContinuation(bubbles: Bubble[], from: number): boolean {
  for (let i = from + 1; i < bubbles.length; i += 1) {
    const next = bubbles[i]!;
    if (next.kind === "assistant") return true;
    // A real user turn ends this one; system markers do not.
    if (next.kind === "user" && !isSystemUserContent(next.content)) return false;
    // Compaction / routing markers are mid-turn events — keep scanning.
  }
  return false;
}

/**
 * Decide whether `cache` can be reused as an append-only prefix of
 * the current `(blocks, activeResponse)`, and if so return the
 * reusable bubble prefix plus the block index to resume walking from.
 *
 * Reuse is valid only when (1) every block before the last cached
 * bubble is reference-identical in the new array — so an in-place edit
 * or history prepend forces a full rebuild — and (2) none of the
 * reused bubbles' lifecycle depends on `activeResponse` (i.e. no reused
 * assistant bubble matches the active response id), since that bubble's
 * rendered state could otherwise change without its blocks changing.
 *
 * :param superseded: create-time chips the current transcript drops, compared
 *     against the set the cached walk used.
 * :returns: ``{prefix, startBlock}`` when reuse is safe, else ``null``.
 */
function reusablePrefix(
  blocks: AnyBlock[],
  activeResponse: ActiveResponse | null,
  interruptedResponses: ReadonlySet<string>,
  cache: BubbleCache,
  superseded: ReadonlySet<number>,
  liveTurnId: string | null,
): { prefix: Bubble[]; startBlock: number } | null {
  if (cache.blocks === null || cache.bubbles.length === 0 || cache.lastBubbleStart <= 0) {
    return null;
  }
  const startBlock = cache.lastBubbleStart;
  // The new array must be at least as long as the finalized prefix region.
  // Checked BEFORE any indexing below: a stale cache whose start points past
  // a now-shorter block array (session switch, history reload) must bail to a
  // full rebuild, not read off the end (crashes chipPendingBeforeRegion).
  if (blocks.length < startBlock) return null;
  // A chip separated from its message by skippable blocks (claude-native's
  // injected `/model` echo) sits BEFORE the re-walk region, because the echo
  // opened its own bubble in between. Rebuild in full so the arriving message
  // can still pick the chip up.
  if (chipPendingBeforeRegion(blocks, startBlock)) return null;
  // The turn chip that supersedes a create-time one usually arrives long after
  // that chip's bubble was finalized into the prefix, so the drop can only be
  // applied by re-walking it. One rebuild on the frame the verdict flips; after
  // it the sets agree again and reuse resumes.
  if (supersededPrefixChanged(superseded, cache.supersededChips, startBlock)) return null;
  // The finalized prefix region must be byte-for-byte (reference-for-
  // reference) unchanged.
  for (let j = 0; j < startBlock; j += 1) {
    if (blocks[j] !== cache.blocks[j]) return null;
  }
  // A tool_result appended since the last walk whose call has no
  // tool_group in the rewalk region folds into a FINALIZED prefix
  // bubble's card — reuse would render that card without its output.
  // Older region results were folded by the rebuild that admitted them.
  // Rid-scoped: a backdated result for a reused callId targets the prefix, not the live group.
  const regionCallIds = new Set<string>();
  for (let j = startBlock; j < blocks.length; j += 1) {
    const blk = blocks[j]!;
    if (blk.type !== "tool_group") continue;
    for (const ex of blk.executions) regionCallIds.add(`${blk.ctx.responseId}:${ex.callId}`);
  }
  for (let j = Math.max(startBlock, cache.blocks.length); j < blocks.length; j += 1) {
    const blk = blocks[j]!;
    if (blk.type === "tool_result" && !regionCallIds.has(`${blk.ctx.responseId}:${blk.callId}`)) {
      return null;
    }
  }
  // Drop every bubble the re-walked region produced — normally just the last
  // one, but a user message and its deferred routing chip come as a pair.
  const dropped = Math.min(cache.lastBubbleCount, cache.bubbles.length);
  const prefix = cache.bubbles.slice(0, cache.bubbles.length - dropped);
  // A reused assistant bubble whose response is still the active one
  // could change lifecycle/error without a block change — don't reuse.
  const activeId = activeResponse?.responseId;
  if (activeId !== undefined) {
    for (const b of prefix) {
      if (b.kind === "assistant" && b.responseId === activeId) return null;
    }
  }
  // Same hazard for the session-driven spinner: the turn that WAS live (its
  // trailing tool showed a spinner) or the one that IS now must be re-walked,
  // not reused, so its tool state settles. Guard both — on an A→B transition A
  // has moved into the prefix carrying its stale spinner, and on a
  // running→idle flip the still-last bubble must drop it.
  const liveIds = [liveTurnId, cache.liveTurnId];
  for (const b of prefix) {
    if (b.kind === "assistant" && liveIds.includes(b.responseId)) return null;
  }
  if (
    interruptedResponses.size > 0 &&
    !continuesStreamingReply(blocks, activeResponse, cache) &&
    prefix.some(
      (bubble) => bubble.kind === "assistant" && interruptedResponses.has(bubble.responseId),
    )
  ) {
    return null;
  }
  return { prefix, startBlock };
}

function continuesStreamingReply(
  blocks: AnyBlock[],
  activeResponse: ActiveResponse | null,
  cache: BubbleCache,
): boolean {
  const tail = cache.bubbles.at(-1);
  if (
    cache.blocks === null ||
    cache.blocks.length > blocks.length ||
    cache.activeResponse !== activeResponse ||
    tail?.kind !== "assistant" ||
    tail.lifecycle !== "streaming" ||
    tail.defaultExpanded
  ) {
    return false;
  }
  for (let index = cache.lastBubbleStart; index < blocks.length; index += 1) {
    const previous = cache.blocks[index];
    const next = blocks[index]!;
    if (previous === next) continue;
    if (next.ctx.responseId !== tail.responseId) return false;
    if (previous === undefined && next.type === "text_chunk") continue;
    if (
      previous?.type !== "text_done" ||
      next.type !== "text_done" ||
      !next.ctx.itemId?.startsWith(LIVE_ITEM_PREFIX) ||
      previous.ctx.itemId !== next.ctx.itemId ||
      previous.ctx.responseId !== next.ctx.responseId
    ) {
      return false;
    }
  }
  return true;
}

/**
 * Whether the supersede verdict changed for any chip inside the reused prefix.
 *
 * Only the prefix matters: a chip at or after `startBlock` is re-walked anyway,
 * so its verdict is applied fresh either way.
 */
function supersededPrefixChanged(
  next: ReadonlySet<number>,
  cached: ReadonlySet<number>,
  startBlock: number,
): boolean {
  for (const j of next) if (j < startBlock && !cached.has(j)) return true;
  for (const j of cached) if (j < startBlock && !next.has(j)) return true;
  return false;
}

/**
 * Whether a still-pairable session/turn chip sits just before `startBlock`.
 *
 * The chip counts as pairable only while every block after it is skippable or
 * a user message — once real assistant output follows, the chip is nobody's
 * verdict-on-a-message and the region can be reused as usual (so a long
 * streaming turn is not rebuilt frame after frame).
 */
function chipPendingBeforeRegion(blocks: AnyBlock[], startBlock: number): boolean {
  // Clamp into bounds: a stale cache can hand us a startBlock past the end of
  // a now-shorter array, and blocks[k] would be undefined (blank-page crash).
  let k = Math.min(startBlock, blocks.length) - 1;
  while (k >= 0 && isChipPairingSkippable(blocks[k]!)) k -= 1;
  if (k < 0) return false;
  const chip = blocks[k]!;
  if (chip.type !== "routing_decision" || !isSessionScopedDecision(chip.routing?.scope))
    return false;
  for (let j = k + 1; j < blocks.length; j += 1) {
    const b = blocks[j]!;
    // A sibling chip waiting on the same message doesn't end the pairing window
    // (see `pairableMessageAfter`); real assistant output does.
    if (b.type === "routing_decision") continue;
    if (!isChipPairingSkippable(b) && b.type !== "user_message") return false;
  }
  return true;
}

/**
 * The core block-walking loop, shared by the full and incremental
 * paths. Starts at `startIndex`, appends bubbles onto a copy of
 * `seedBubbles` (the reused finalized prefix, or `[]`), and reports
 * where the final bubble's group started so the cache can resume there
 * next time.
 *
 * :param startIndex: block index to begin walking from.
 * :param seedBubbles: already-built bubbles to prepend (reused by
 *     reference); copied, not mutated.
 * :param subIndexByResp: seeded count of assistant bubbles already
 *     emitted per responseId, so streaming-only bubbles (no itemId)
 *     keep stable `stableId`s across the reuse boundary.
 * :returns: the bubble list, the block index where the last bubble began
 *     (``-1`` if no bubbles were produced at all), and how many bubbles that
 *     final region produced — counted, not assumed: a chip deferred below its
 *     user message widens the region back to the chip, and anything rendering
 *     in between (claude-native's injected `/model` echo) is inside it too.
 * :param superseded: whole-transcript block indexes of create-time chips the
 *     first turn repeats verbatim; they render nothing and claim no message.
 */
function walkBubbles(
  blocks: AnyBlock[],
  activeResponse: ActiveResponse | null,
  interruptedResponses: ReadonlySet<string>,
  startIndex: number,
  seedBubbles: Bubble[],
  subIndexByResp: Map<string, number>,
  superseded: ReadonlySet<number>,
  liveTurnId: string | null = null,
): { bubbles: Bubble[]; lastBubbleStart: number; lastBubbleCount: number } {
  const bubbles: Bubble[] = [...seedBubbles];
  // Re-announcements refresh one spinner, which may already be in the reused prefix.
  let compactionLoadingIndex = -1;
  // Streamed bubbles already in the reused prefix keep their numbers per opener.
  const liveIndexByOpener = new Map<string, number>();
  for (let j = 0; j < seedBubbles.length; j += 1) {
    const b = seedBubbles[j]!;
    const kind = b.kind;
    if (kind === "compaction_loading") {
      compactionLoadingIndex = j;
    } else if (kind === "assistant" && b.liveOpener !== undefined) {
      liveIndexByOpener.set(b.liveOpener, (liveIndexByOpener.get(b.liveOpener) ?? 0) + 1);
    }
  }
  // One cross-bubble result index per walk: the relay backdates a
  // delayed function_call_output to its ORIGINAL turn's response id, so
  // a result can sit outside its call's bubble; pairing is keyed
  // (responseId, callId) across the walked range so a reused callId
  // can't adopt another turn's output. `reusablePrefix` rejects reuse
  // when a new result would target the prefix, so the range always
  // covers the pair.
  const crossBubbleResults = new Map<string, ToolResultBlock>();
  for (let j = startIndex; j < blocks.length; j += 1) {
    const blk = blocks[j]!;
    if (blk.type === "tool_result") {
      crossBubbleResults.set(`${blk.ctx.responseId}:${blk.callId}`, blk);
    }
  }
  const workBesideNotice = createNoticeWorkLookup(blocks);
  // A session/turn chip reads as the verdict on the message that triggered it,
  // so it renders below that message. Persistence order varies by harness:
  // native paths write the decision first, others write it after.
  const deferred = deferredRoutingChips(blocks, startIndex, superseded);
  // Bubble count at the moment the walk reached each deferred chip, so a
  // message pairing back to that chip can count every bubble the widened
  // region produced (the `/model` echo between them renders its own bubble).
  const bubbleCountAtChip = new Map<number, number>();
  // Block index where the most recently pushed bubble's region started, the
  // bubble count when that region opened, and how many bubbles it produced.
  let lastBubbleStart = bubbles.length > 0 ? 0 : -1;
  let lastBubbleCount = 1;
  let i = startIndex;
  let expandNextAssistantResponseId: string | null = null;

  while (i < blocks.length) {
    const b = blocks[i]!;

    // Lifecycle markers don't render — they exist for the streaming
    // reducer and the eager URL update, not the renderer.
    if (isNonRenderingBlock(b)) {
      // A new lifecycle edge means the next assistant group is a distinct
      // response, even if a harness happens to reuse the same response id.
      expandNextAssistantResponseId = null;
      i += 1;
      continue;
    }

    // A sub-agent notice joins the assistant work beside it so it folds with
    // that work. With no work after it yet it stands alone, and the run is one
    // re-walk region so all of it can join the work that arrives next.
    if (isSubagentActivityBlock(b) && workBesideNotice(i, 1) === undefined) {
      lastBubbleStart = i;
      lastBubbleCount = 0;
      for (; i < blocks.length && isNoticeTransparent(blocks[i]!); i += 1) {
        const notice = blocks[i]!;
        if (isNonRenderingBlock(notice)) expandNextAssistantResponseId = null;
        if (!isSubagentActivityBlock(notice)) continue;
        bubbles.push({
          kind: "subagent_activity",
          itemId: notice.ctx.itemId ?? `subagent_activity_${i}`,
          data: notice.data,
        });
        lastBubbleCount += 1;
      }
      continue;
    }

    if (b.type === "user_message" || isTerminalCommandInput(b)) {
      // A native harness can accept a steering message without ending the
      // response already in progress. In persisted history that user message
      // has the same response id as assistant work immediately before it.
      // The answer and the resumed work then share one assistant bubble; do
      // not hide the answer merely because more work followed it.
      expandNextAssistantResponseId =
        b.type === "user_message" ? midResponseUserMessageId(blocks, i) : null;
      const chipIndexes = deferred.byMessage.get(i);
      const firstChip = chipIndexes?.[0];
      // The pair's region starts at whichever block came first, so an
      // incremental re-walk rebuilds both bubbles together — plus whatever
      // rendered in between, hence the recorded count rather than `i`'s.
      lastBubbleStart = firstChip !== undefined ? Math.min(firstChip, i) : i;
      const regionBubbleStart =
        firstChip !== undefined
          ? (bubbleCountAtChip.get(firstChip) ?? bubbles.length)
          : bubbles.length;
      bubbles.push({
        kind: "user",
        itemId: b.ctx.itemId ?? `user_${i}`,
        content:
          b.type === "user_message" ? b.content : [{ type: "input_text", text: `!${b.input}` }],
        ...(b.type === "terminal_command" ? { shellCommand: b.input } : {}),
        ...(b.type === "user_message" && b.origin !== undefined ? { origin: b.origin } : {}),
        ...(b.ctx.createdBy !== undefined ? { createdBy: b.ctx.createdBy } : {}),
        // Server stamp on cold load, client stamp while live — display
        // only, so either clock is correct here.
        ...(b.ctx.createdAtS !== undefined || b.ctx.clientCreatedAtS !== undefined
          ? { createdAtS: b.ctx.createdAtS ?? b.ctx.clientCreatedAtS }
          : {}),
        // Carry the optimistic temp id (when promoted) so bubbleKey holds
        // steady across the optimistic→committed swap — no remount/flink.
        stableKey: b.type === "user_message" ? b.stableKey : undefined,
      });
      if (chipIndexes !== undefined) {
        for (const chipIndex of chipIndexes) {
          bubbles.push(routingChipBubble(blocks[chipIndex] as RoutingDecisionBlock, chipIndex));
        }
      }
      lastBubbleCount = bubbles.length - regionBubbleStart;
      i += 1;
      continue;
    }

    if (b.type === "compaction_loading") {
      // One compaction → one spinner. A long compaction re-announces
      // in_progress on every status poll, so a spinner for this compaction
      // may already be on screen; refresh it in place — preferring the
      // server-reported start as the elapsed anchor — instead of stacking
      // another spinner that completion would then orphan.
      if (compactionLoadingIndex !== -1) {
        const prev = bubbles[compactionLoadingIndex] as Extract<
          Bubble,
          { kind: "compaction_loading" }
        >;
        bubbles[compactionLoadingIndex] = { ...prev, createdAtS: b.startedAtS ?? prev.createdAtS };
        lastBubbleStart = i;
        lastBubbleCount = 0;
        i += 1;
        continue;
      }
      lastBubbleStart = i;
      lastBubbleCount = 1;
      compactionLoadingIndex = bubbles.length;
      bubbles.push({
        kind: "compaction_loading",
        itemId: b.ctx.itemId ?? `compaction_loading_${i}`,
        createdAtS: b.startedAtS ?? b.ctx.clientCreatedAtS,
      });
      i += 1;
      continue;
    }

    if (b.type === "compaction") {
      // Work can land after the spinner; remove it without rescanning settled history.
      if (compactionLoadingIndex !== -1) {
        bubbles.splice(compactionLoadingIndex, 1);
        compactionLoadingIndex = -1;
      }
      lastBubbleStart = i;
      lastBubbleCount = 1;
      bubbles.push({
        kind: "compaction",
        itemId: b.ctx.itemId ?? `compaction_${i}`,
      });
      i += 1;
      continue;
    }

    if (b.type === "routing_decision") {
      // The create-time pick the first turn immediately repeats — the turn
      // chip stands for both, so this one renders nothing.
      if (superseded.has(i)) {
        i += 1;
        continue;
      }
      // Emitted below the user message that follows it, once that bubble exists.
      if (deferred.indexes.has(i)) {
        bubbleCountAtChip.set(i, bubbles.length);
        i += 1;
        continue;
      }
      // Standalone muted chip at its transcript position, never folded into an
      // adjacent assistant bubble. Sub-agent decisions stay inline where they
      // occur — they belong to the spawn, not to the user's message.
      lastBubbleStart = i;
      lastBubbleCount = 1;
      bubbles.push(routingChipBubble(b, i));
      i += 1;
      continue;
    }

    // Open an assistant bubble: ONE bubble per user turn. Collect every
    // subsequent assistant-side block up to the next user/compaction/
    // routing boundary, REGARDLESS of response id. A response-id change
    // between two assistant blocks with no user message between them is
    // a continuation of the same turn, not a new one — native harnesses
    // emit reasoning before the edge that names the turn (rid "") and
    // stream text as `live:` previews, and codex's step-wise (goal/plan)
    // turns publish a distinct response id PER STEP while the items all
    // carry the thread id. Splitting on any of those rendered one turn
    // as several fragment bubbles live (each folding into its own
    // "Worked for" row) that merged back into one on reload. The group
    // tracks the LAST real response id it saw, so lifecycle matching
    // against `activeResponse` follows the live edge. Blocks that carry
    // a DISTINCT id on purpose still open their own bubble: deny/failure
    // sentinels (`policy_denied` / `error`) are not part of the turn's
    // work, and REQUEST-phase elicitations are stamped a unique id
    // precisely so they stand alone (`isStandaloneElicitationBubble`).
    // Question/plan cards split the turn on their own (see
    // `isUserInputElicitationBlock`) — they carry the turn's id, but the
    // user answering one is a boundary, not a step of the work.
    let groupResponseId = isSubagentActivityBlock(b) ? "" : b.ctx.responseId; // never a notice's own id
    const groupStart = i;
    // Sentinel-headed groups never absorb a different turn's blocks, in
    // either direction (see the id-change handling below).
    const groupOpenedOnSentinel = isStandaloneSentinelBlock(b);
    // A question/plan card is the user's own answer point, so it takes a
    // bubble of its own even under the turn's response id.
    const groupOpenedOnUserInput = isUserInputElicitationBlock(b);
    while (i < blocks.length) {
      const cur = blocks[i]!;
      // Break on boundaries that start a new top-level bubble. Include
      // `compaction_loading` so in-progress compaction spinners are not
      // silently absorbed into the preceding assistant bubble (they share
      // the previous response's `responseId` because the BlockStream
      // carries `state.responseId` into `ctx()` for all events).
      if (
        cur.type === "user_message" ||
        isTerminalCommandInput(cur) ||
        cur.type === "compaction" ||
        cur.type === "compaction_loading" ||
        cur.type === "routing_decision"
      )
        break;
      if (isNonRenderingBlock(cur)) {
        i += 1;
        continue;
      }
      // Break at a question/plan card the same way a user message
      // breaks: the work before it and the work after the answer are
      // separate stretches, each folding under its own "Worked for".
      if (i > groupStart && (groupOpenedOnUserInput || isUserInputElicitationBlock(cur))) break;
      if (isSubagentActivityBlock(cur)) {
        // A notice stays in its turn's bubble until committed work from another
        // response follows it, then opens that response's bubble: a native fold
        // that has shown never reopens to show the new response streaming.
        if (
          i > groupStart &&
          (groupOpenedOnSentinel || noticeSeparatesResponses(workBesideNotice, groupStart, i))
        ) {
          break;
        }
        i += 1;
        continue;
      }
      // A bare tool_result never renders standalone (it folds into its
      // call's card by callId) — don't let a backdated one split the
      // open bubble. Anonymous blocks never carry turn identity.
      const curRid = cur.ctx.responseId;
      if (cur.type !== "tool_result" && !isAnonymousRid(curRid) && curRid !== groupResponseId) {
        if (
          !isAnonymousRid(groupResponseId) &&
          (isStandaloneSentinelBlock(cur) || groupOpenedOnSentinel)
        ) {
          break;
        }
        groupResponseId = curRid;
      }
      i += 1;
    }
    const groupBlocks = blocks.slice(groupStart, i).filter(isAssistantSideBlock);
    // A group of only tool_results renders nothing itself — skip it so
    // an orphan late output doesn't paint an empty assistant bubble.
    if (groupBlocks.length > 0 && groupBlocks.every((bk) => bk.type === "tool_result")) {
      continue;
    }
    const lifecycle =
      groupHasInterruptedText(groupBlocks) || interruptedResponses.has(groupResponseId)
        ? "cancelled"
        : activeResponse?.responseId === groupResponseId
          ? activeResponse.state
          : "completed";
    const error = activeResponse?.responseId === groupResponseId ? activeResponse.error : null;

    const subIndex = subIndexByResp.get(groupResponseId) ?? 0;
    subIndexByResp.set(groupResponseId, subIndex + 1);
    // Absorbed tool_results don't key the bubble: a backdated one would flip stableId mid-stream.
    // Skip `live:` preview ids for keying — the authoritative item
    // replaces the preview in place, and keying off the transient id
    // would remount the whole bubble at that swap.
    const firstItemId =
      groupBlocks.find(
        (bk) =>
          bk.type !== "tool_result" &&
          bk.ctx.itemId !== null &&
          !bk.ctx.itemId.startsWith(LIVE_ITEM_PREFIX),
      )?.ctx.itemId ?? null;
    // A bubble opened by a streamed block is keyed by that block's response id: ids that
    // commit afterwards (a tool call, the id stamped onto its text) or a later step's
    // response id would otherwise change the key and remount the reply mid-turn.
    const opener = groupBlocks.find((bk) => bk.type !== "tool_result");
    const liveOpener =
      opener !== undefined && arrivedLive(opener) && !isAnonymousRid(opener.ctx.responseId)
        ? opener.ctx.responseId
        : undefined;
    let stableId = firstItemId ?? `${groupResponseId}:${subIndex}`;
    if (liveOpener !== undefined) {
      const liveIndex = liveIndexByOpener.get(liveOpener) ?? 0;
      liveIndexByOpener.set(liveOpener, liveIndex + 1);
      stableId = `${liveOpener}:live:${liveIndex}`;
    }

    lastBubbleStart = groupStart;
    lastBubbleCount = 1;
    // A notice is stamped when the sub-agent reported, not when this turn worked.
    const workBlocks = groupBlocks.filter((bk) => !isSubagentActivityBlock(bk));
    const workedForS = turnWorkedForS(workBlocks);
    const lastActivityAtS = turnLastActivityAtS(workBlocks);
    // Freshest stamp in the group — server stamp on cold load, client
    // stamp while live, either clock display-only. The max tracks latest
    // activity and never jumps back for a backdated tail block.
    // A delayed result backdated to an earlier turn is absorbed into this
    // group but renders into its own turn's card (crossBubbleResults), so
    // only results whose call lives here count as this bubble's activity.
    const localResultKeys = new Set<string>();
    for (const bk of groupBlocks) {
      if (bk.type === "tool_group") {
        for (const ex of bk.executions) {
          localResultKeys.add(`${bk.ctx.responseId}:${ex.callId}`);
        }
      }
    }
    const groupCreatedAtS = workBlocks
      .filter(
        (bk) =>
          bk.type !== "tool_result" || localResultKeys.has(`${bk.ctx.responseId}:${bk.callId}`),
      )
      .map((bk) => bk.ctx.createdAtS ?? bk.ctx.clientCreatedAtS)
      .reduce<number | undefined>(
        (freshest, v) =>
          v !== undefined && (freshest === undefined || v > freshest) ? v : freshest,
        undefined,
      );
    bubbles.push({
      kind: "assistant",
      responseId: groupResponseId,
      stableId,
      itemIds: groupBlocks.flatMap(itemIdsShownBy),
      ...(liveOpener !== undefined ? { liveOpener } : {}),
      lifecycle,
      error,
      // `sessionLive` spins this turn's trailing tools when the session is
      // running and this is the newest turn — for a harness with no streaming
      // `activeResponse`. `lifecycle` (and thus fork/fold) is untouched.
      items: buildAssistantItems(
        groupBlocks,
        lifecycle,
        crossBubbleResults,
        liveTurnId !== null && groupResponseId === liveTurnId,
        workBlocks,
      ),
      ...(workedForS !== undefined ? { workedForS } : {}),
      ...(lastActivityAtS !== undefined ? { lastActivityAtS } : {}),
      ...(groupCreatedAtS !== undefined ? { createdAtS: groupCreatedAtS } : {}),
      ...(expandNextAssistantResponseId !== null &&
      groupBlocks.some((block) => block.ctx.responseId === expandNextAssistantResponseId)
        ? { defaultExpanded: true }
        : {}),
    });
    expandNextAssistantResponseId = null;
  }

  return { bubbles, lastBubbleStart, lastBubbleCount };
}

/** Build the standalone chip bubble for a routing-decision block. */
function routingChipBubble(b: RoutingDecisionBlock, index: number): Bubble {
  return {
    kind: "routing_decision",
    itemId: b.ctx.itemId ?? `routing_${index}`,
    model: b.model,
    applied: b.applied,
    rationale: b.rationale,
    ...(b.agent !== undefined && { agent: b.agent }),
    routing: routingExtras(b.routing),
  };
}

/**
 * Pair each user message with the routing decision it triggered, for the chips
 * that need moving to land below their message.
 *
 * A session/turn decision is adjacent to the message it routes — only
 * non-content blocks may sit between (see `isChipPairingSkippable`) — but on
 * which side depends on the harness: native paths persist and stream the
 * decision BEFORE the message,
 * every other path after. Only the before-case needs deferring; a chip already
 * following its message renders below it at its own position. Adjacency keeps
 * the pair inside the incremental re-walk region, since a user bubble stays the
 * last bubble until some later block opens the next one. Sub-agent decisions,
 * and chips with no user message on either side, stay strictly in item order.
 *
 * :param startIndex: first block the walk will visit; earlier blocks belong to
 *     the reused prefix and are already placed. The neighbour lookup still
 *     reaches back across that boundary, so the pairing a region gets never
 *     depends on where the walk resumed.
 * :param superseded: chip indexes that render nothing, so they neither claim a
 *     message nor block the chip that does.
 * :returns: ``byMessage`` (user block index → chip block index) plus the set of
 *     chip indexes to skip when the walk reaches them.
 */
function deferredRoutingChips(
  blocks: AnyBlock[],
  startIndex: number,
  superseded: ReadonlySet<number>,
): { byMessage: Map<number, number[]>; indexes: Set<number> } {
  const byMessage = new Map<number, number[]>();
  const indexes = new Set<number>();
  for (let j = startIndex; j < blocks.length; j += 1) {
    const chip = blocks[j]!;
    if (chip.type !== "routing_decision" || !isSessionScopedDecision(chip.routing?.scope)) continue;
    if (superseded.has(j)) continue;
    // Already below its message — leave it where it is.
    if (adjacent(blocks, j, -1)?.type === "user_message") continue;
    const next = pairableMessageAfter(blocks, j, superseded);
    if (next !== null) {
      const chips = byMessage.get(next) ?? [];
      chips.push(j);
      byMessage.set(next, chips);
      indexes.add(j);
    }
  }
  return { byMessage, indexes };
}

/**
 * Index of the user message a chip at `from` routes, looking forward.
 *
 * Steps over the non-content blocks `adjacent` skips, plus the sibling chips
 * that are themselves waiting on the same message: a create with Smart Routing
 * as BOTH model and harness records the pick as a `session` chip, and the first
 * turn records its own `turn` chip, so two chips sit above the session's first
 * message. Neither is a content block between them, so both belong below the
 * message, in transcript order. Superseded chips render nothing, so they are
 * stepped over too. A sub-agent chip is NOT stepped over — it renders standalone
 * where it occurs, and moving a session chip past it would reorder the two.
 */
function pairableMessageAfter(
  blocks: AnyBlock[],
  from: number,
  superseded: ReadonlySet<number>,
): number | null {
  for (let k = from + 1; k < blocks.length; k += 1) {
    const b = blocks[k]!;
    if (isChipPairingSkippable(b)) continue;
    if (b.type === "user_message") return k;
    if (
      b.type === "routing_decision" &&
      (superseded.has(k) || isSessionScopedDecision(b.routing?.scope))
    ) {
      continue;
    }
    return null;
  }
  return null;
}

/**
 * Every routing chip that renders nothing because a later one stands for it.
 *
 * Two independent repeats, both resolved over the whole transcript: a
 * create-time pick the first turn repeats, and an in-harness spawn gate whose
 * resulting child session repeats it.
 *
 * :returns: block indexes of the chips that render nothing.
 */
function supersededRoutingChips(blocks: AnyBlock[]): Set<number> {
  const superseded = supersededCreateRoutingChips(blocks);
  for (const index of supersededSpawnGateRoutingChips(blocks)) superseded.add(index);
  return superseded;
}

/**
 * Spawn-gate `native_subagent` chips the resulting `child_session` chip repeats.
 *
 * One spawn produces two decisions: the in-harness gate sizes the task, and
 * then the child session it created routes its own first message. To the user
 * that is one decision about one spawn, so it renders as one chip — the
 * `child_session` row, which is strictly more informative: it names the
 * spawned agent (the gate row has no agent, so it labels itself "Session")
 * and the arm the child actually runs, with the gate's own pick still shown as
 * the row's `raw_model` when a tier substitution moved it.
 *
 * Three cases deliberately stay two chips:
 *
 * - a deny→honor pair (an unapplied gate verdict, then an applied one) — the
 *   failed attempt is the point;
 * - two different spawns, which never share both a rationale and an arm;
 * - a pair whose verdicts genuinely differ, which is not a repeat at all.
 *
 * :returns: block indexes of the gate chips that render nothing.
 */
function supersededSpawnGateRoutingChips(blocks: AnyBlock[]): Set<number> {
  const superseded = new Set<number>();
  for (let j = 0; j < blocks.length; j += 1) {
    const chip = blocks[j]!;
    if (chip.type !== "routing_decision" || chip.routing?.scope !== "native_subagent") continue;
    const later = nextRoutingDecision(blocks, j);
    if (later === null || later.routing?.scope !== "child_session") continue;
    if (sameSpawnVerdict(chip, later)) superseded.add(j);
  }
  return superseded;
}

/**
 * Whether a gate chip and the child-session chip after it decide one spawn.
 *
 * The two rows carry no shared spawn id — different decision ids, no agent name
 * on the gate row, and minutes can pass between them — so the pairing key is
 * the verdict itself: the same non-empty rationale (the router scored the same
 * task text twice) AND the child running the arm the gate picked (its
 * `raw_model`, when the workspace served a different model of that tier, else
 * its `model`). Both must hold, so two same-arm spawns of different tasks, or
 * two different verdicts about one task, still render separately.
 */
function sameSpawnVerdict(gate: RoutingDecisionBlock, child: RoutingDecisionBlock): boolean {
  if (!gate.applied || !child.applied) return false;
  if (gate.rationale.length === 0 || gate.rationale !== child.rationale) return false;
  return bareModelId(gate.model) === bareModelId(child.routing?.rawModel ?? child.model);
}

/**
 * A model id without its catalog prefix, for comparing two spellings of one arm
 * (`"databricks-claude-opus-4-8"` and the router's own `"claude-opus-4-8"`).
 */
function bareModelId(model: string): string {
  const lower = model.toLowerCase();
  return lower.startsWith("databricks-") ? lower.slice("databricks-".length) : lower;
}

/**
 * Create-time `session` chips whose verdict the first turn repeats verbatim.
 *
 * A create with Smart Routing records the pick as a `session`-scope chip, then
 * the session's first turn routes again and records the same model + harness as
 * a `turn`-scope chip. Two router calls, two audit rows — but identical chips,
 * one above the user's message and one below it. The turn chip stands for the
 * pair (it is the one that pairs below the message), so the create-time chip is
 * dropped. A create-time pick the turn then CHANGES (or a failed create-time
 * route, recorded as an unapplied `"unavailable"` row) still renders: those two
 * chips say different things.
 *
 * Scanned over the whole transcript rather than from the walk's resume point,
 * and paired by decision ORDER rather than adjacency: neither what rendered in
 * between nor which turn group the two landed in changes whether they are the
 * same verdict twice. A spawn decision (`native_subagent` / `child_session`) is
 * never the supersessor here — a deny-then-honor spawn pair is two real
 * decisions; the one spawn repeat that does collapse has its own rule in
 * `supersededSpawnGateRoutingChips`.
 *
 * :returns: block indexes of the chips that render nothing.
 */
function supersededCreateRoutingChips(blocks: AnyBlock[]): Set<number> {
  const superseded = new Set<number>();
  for (let j = 0; j < blocks.length; j += 1) {
    const chip = blocks[j]!;
    if (chip.type !== "routing_decision" || chip.routing?.scope !== "session") continue;
    const later = nextRoutingDecision(blocks, j);
    if (later === null || later.routing?.scope !== "turn") continue;
    if (sameRoutingVerdict(chip, later)) superseded.add(j);
  }
  return superseded;
}

/**
 * The next routing decision after `from`, whatever renders in between.
 *
 * Deliberately not `adjacent`: that only steps over blocks allowed to sit
 * between a chip and the message it routes, so anything a session did while
 * booting — narration, an earlier message, a whole finished response — read as
 * "these two are unrelated" and both chips rendered. Whether one verdict was
 * recorded twice is a question about their order, not their proximity, so this
 * looks past every intervening block and past turn-group boundaries.
 */
function nextRoutingDecision(blocks: AnyBlock[], from: number): RoutingDecisionBlock | null {
  for (let k = from + 1; k < blocks.length; k += 1) {
    const b = blocks[k]!;
    if (b.type === "routing_decision") return b;
  }
  return null;
}

/** Whether two routing chips advertise the same pick (model, harness, applied). */
function sameRoutingVerdict(a: RoutingDecisionBlock, b: RoutingDecisionBlock): boolean {
  return (
    a.model === b.model &&
    a.applied === b.applied &&
    (a.routing?.harness ?? null) === (b.routing?.harness ?? null) &&
    (a.agent ?? null) === (b.agent ?? null)
  );
}

/** Lifecycle markers that produce no bubble of their own. */
function isNonRenderingBlock(b: AnyBlock): boolean {
  return b.type === "response_start" || b.type === "response_end";
}

/**
 * Blocks that may sit between a routing chip and the message it routes.
 *
 * Wider than "renders nothing": `slash_command` is harness plumbing —
 * claude-native applies a routed model by typing `/model <alias>` into its TUI
 * and that injection round-trips through the transcript between the decision
 * and the user's own message — but it DOES render, as its own assistant
 * bubble, so a region spanning it produces more bubbles than the pair.
 */
function isChipPairingSkippable(b: AnyBlock): boolean {
  return isNonRenderingBlock(b) || b.type === "slash_command";
}

/** Nearest neighbour of `from` in `step` direction, skipping non-content blocks. */
function adjacent(
  blocks: AnyBlock[],
  from: number,
  step: 1 | -1,
): { type: AnyBlock["type"]; index: number } | null {
  for (let k = from + step; k >= 0 && k < blocks.length; k += step) {
    const b = blocks[k]!;
    if (isChipPairingSkippable(b)) continue;
    return { type: b.type, index: k };
  }
  return null;
}

/**
 * Server epoch seconds of the turn's newest block, when known. Lets the
 * renderer tell a JUST-active trace (a reload can land in a step-wise
 * turn's between-step gap, where everything else reads settled) from
 * genuinely old history.
 */
function turnLastActivityAtS(groupBlocks: AnyBlock[]): number | undefined {
  let latest: number | undefined;
  for (const b of groupBlocks) {
    const at = b.ctx.createdAtS;
    if (at !== undefined && (latest === undefined || at > latest)) latest = at;
  }
  return latest;
}

/**
 * Wall-clock seconds between a turn's first and last block, when both
 * ends carry a usable stamp from the SAME clock. Live-streamed blocks
 * carry page-relative `ctx.timestamp` (sub-second precision); reloaded
 * history carries server `ctx.createdAtS` (epoch seconds). A bubble
 * that mixes the two clocks (page loaded mid-turn) yields `undefined`
 * rather than a cross-clock span — the FIRST block's clock decides
 * which branch is tried: a live-stamped first block only ever pairs
 * with a live-stamped last, an epoch-stamped first only with an
 * epoch-stamped last, and either mixed direction fails both guards.
 */
function turnWorkedForS(groupBlocks: AnyBlock[]): number | undefined {
  const first = groupBlocks[0];
  const last = groupBlocks[groupBlocks.length - 1];
  if (first === undefined || last === undefined || first === last) return undefined;
  const clock = sharedClock(first, last);
  return clock === undefined ? undefined : secondsOn(clock, first, last);
}

type TurnClock = "page" | "server";

/** The clock both ends of a span carry, page clock first (see `turnWorkedForS`). */
function sharedClock(first: AnyBlock, last: AnyBlock): TurnClock | undefined {
  if (first.ctx.timestamp > 0 && last.ctx.timestamp >= first.ctx.timestamp) return "page";
  const firstCreated = first.ctx.createdAtS;
  const lastCreated = last.ctx.createdAtS;
  if (firstCreated !== undefined && lastCreated !== undefined && lastCreated >= firstCreated) {
    return "server";
  }
  return undefined;
}

/** Seconds from `from` to `to` on `clock`, negative when `to` came first. */
function secondsOn(clock: TurnClock, from: AnyBlock, to: AnyBlock): number | undefined {
  const stamp = ({ ctx }: AnyBlock): number | undefined => {
    if (clock === "server") return ctx.createdAtS;
    return ctx.timestamp > 0 ? ctx.timestamp : undefined;
  };
  const start = stamp(from);
  const end = stamp(to);
  return start === undefined || end === undefined ? undefined : end - start;
}

/**
 * How far into the turn's work a task marker landed, on the clock that spans the
 * turn. A journal write's marker can be recorded just before the call it marks,
 * so one ahead of the turn's first work counts from its start.
 */
function taskMarkerElapsedS(turnWork: AnyBlock[], marker: NativeToolBlock): number | undefined {
  const first = turnWork[0];
  const last = turnWork[turnWork.length - 1];
  if (first === undefined || last === undefined || readTaskActivity(marker.data) === null) {
    return undefined;
  }
  const clock = sharedClock(first, last);
  const elapsed = clock === undefined ? undefined : secondsOn(clock, first, marker);
  return elapsed === undefined ? undefined : Math.max(0, elapsed);
}

function isSubagentActivityBlock(
  b: AnyBlock,
): b is NativeToolBlock & { toolType: "subagent_activity" } {
  return b.type === "native_tool" && b.toolType === "subagent_activity";
}

/**
 * What a notice looks past to find the work beside it: other notices, and
 * blocks that never render on their own.
 */
function isNoticeTransparent(b: AnyBlock): boolean {
  return (
    isSubagentActivityBlock(b) ||
    isNonRenderingBlock(b) ||
    b.type === "tool_result" ||
    b.type === "file"
  );
}

type NoticeWorkLookup = (
  index: number,
  step: 1 | -1,
  committedOnly?: boolean,
  floor?: number,
) => AnyBlock | undefined;

/** Neighboring notices share skipped spans; avoid rescanning an activity burst for every notice. */
function createNoticeWorkLookup(blocks: AnyBlock[]): NoticeWorkLookup {
  const nextWork = new Map<number, number>();
  const previousWork = new Map<number, number>();
  const nextCommittedWork = new Map<number, number>();
  const previousCommittedWork = new Map<number, number>();
  return (index, step, committedOnly = false, floor = 0) => {
    const cache =
      step === 1
        ? committedOnly
          ? nextCommittedWork
          : nextWork
        : committedOnly
          ? previousCommittedWork
          : previousWork;
    const skipped: number[] = [];
    let found = -1;
    for (let k = index + step; k >= 0 && k < blocks.length; k += step) {
      const cached = cache.get(k);
      if (cached !== undefined) {
        found = cached;
        break;
      }
      skipped.push(k);
      const b = blocks[k]!;
      if (isNoticeTransparent(b)) continue;
      if (
        !isAssistantSideBlock(b) ||
        isStandaloneSentinelBlock(b) ||
        isUserInputElicitationBlock(b)
      ) {
        break;
      }
      if (!committedOnly || isCommittedBlock(b)) {
        found = k;
        break;
      }
    }
    for (const skippedIndex of skipped) cache.set(skippedIndex, found);
    return found >= floor ? blocks[found] : undefined;
  };
}

/**
 * A server item, whose response id is the same live and on reload. Live deltas
 * carry the active response's id instead, and previews carry none.
 */
function isCommittedBlock(b: AnyBlock): boolean {
  const { itemId, responseId } = b.ctx;
  return itemId !== null && !itemId.startsWith(LIVE_ITEM_PREFIX) && !isAnonymousRid(responseId);
}

/**
 * Whether the committed work on either side of the notice at `index` belongs to
 * different responses: one stopped, and the next started after the notice.
 */
function noticeSeparatesResponses(
  workBesideNotice: NoticeWorkLookup,
  groupStart: number,
  index: number,
): boolean {
  const before = workBesideNotice(index, -1, true, groupStart);
  const after = workBesideNotice(index, 1, true);
  return (
    before !== undefined && after !== undefined && before.ctx.responseId !== after.ctx.responseId
  );
}

/** Filter to blocks that participate in assistant rendering. */
function isAssistantSideBlock(b: AnyBlock): boolean {
  return (
    b.type !== "user_message" &&
    !isTerminalCommandInput(b) &&
    b.type !== "compaction" &&
    // compaction_loading has its own top-level bubble slot and must not
    // end up in an assistant bubble's item list.
    b.type !== "compaction_loading" &&
    // routing_decision is a standalone top-level chip, not an assistant item.
    b.type !== "routing_decision" &&
    b.type !== "response_start" &&
    b.type !== "response_end" &&
    // FileBlock is currently deferred from rendering; skip silently.
    b.type !== "file"
  );
}

/**
 * Whether a user message interrupted assistant work in the same response.
 *
 * Native harnesses persist a steered message with the active response id. A
 * normal next-turn message has a new response id, so comparing it with the
 * preceding assistant work distinguishes the two without inspecting message
 * wording. Runtime system messages and subagent activity are skipped; response
 * lifecycle markers remain hard boundaries. Empty ids are provisional
 * live-stream values, not durable turn identity, and are deliberately ignored.
 */
function midResponseUserMessageId(blocks: AnyBlock[], index: number): string | null {
  const user = blocks[index];
  if (
    user?.type !== "user_message" ||
    isAnonymousRid(user.ctx.responseId) ||
    isSystemUserContent(user.content)
  ) {
    return null;
  }
  for (let previousIndex = index - 1; previousIndex >= 0; previousIndex -= 1) {
    const previous = blocks[previousIndex]!;
    if (isNonRenderingBlock(previous)) return null;
    if (isSubagentActivityBlock(previous)) continue;
    if (previous.type === "user_message" && isSystemUserContent(previous.content)) continue;
    return isAssistantSideBlock(previous) && previous.ctx.responseId === user.ctx.responseId
      ? user.ctx.responseId
      : null;
  }
  return null;
}

/** Return true when persisted text marks the assistant turn interrupted. */
function groupHasInterruptedText(blocks: AnyBlock[]): boolean {
  return blocks.some((b) => b.type === "text_done" && b.interrupted === true);
}

/**
 * Walk an assistant bubble's blocks and produce its `RenderItem[]`.
 *
 * Implements: text-run grouping with trailing-empty-message dedup,
 * reasoning-run grouping, tool↔result pairing via the walk-wide
 * `crossBubbleResults` index keyed `(responseId, callId)` — covering
 * this bubble's own results and delayed cross-turn outputs alike,
 * while a reused callId can never adopt another turn's output —
 * and tool-state derivation from bubble lifecycle plus the trailing
 * live tool phase. `turnWork` is the span `turnWorkedForS` measures,
 * which task markers measure their place in the turn against.
 */
function buildAssistantItems(
  groupBlocks: AnyBlock[],
  lifecycle: ActiveResponse["state"],
  crossBubbleResults: Map<string, ToolResultBlock>,
  sessionLive = false,
  turnWork: AnyBlock[] = [],
): RenderItem[] {
  // Results render only by folding into a call's card — strip them so
  // an absorbed out-of-band result can't split a text/reasoning run.
  const blocks = groupBlocks.filter((b) => b.type !== "tool_result");
  const liveToolCallIds = trailingLiveToolCallIds(blocks, lifecycle, sessionLive);

  // Pre-compute: is there any non-empty TextDone in this bubble?
  // Used to drop trailing-empty assistant messages — the server
  // emits one real-text + one empty trailing message item per
  // response, and the empty one would otherwise render as a blank
  // bubble line.
  const hasNonEmptyTextDone = blocks.some((b) => b.type === "text_done" && b.fullText.length > 0);

  const items: RenderItem[] = [];
  let textCount = 0;
  let i = 0;
  while (i < blocks.length) {
    const b = blocks[i]!;

    // Group consecutive text blocks into runs, splitting each run by
    // `text_done` boundaries. Each `text_done` ends one logical
    // message; trailing chunks without a `text_done` form an
    // in-progress tail.
    if (TEXT_BLOCK_TYPES.has(b.type)) {
      const start = i;
      while (i < blocks.length && TEXT_BLOCK_TYPES.has(blocks[i]!.type)) i += 1;
      const run = blocks.slice(start, i);
      let chunkStart = 0;
      for (let k = 0; k < run.length; k += 1) {
        if (run[k]!.type === "text_done") {
          const slice = run.slice(chunkStart, k + 1);
          // Every segment takes an ordinal, so dropping an empty one doesn't renumber the rest.
          const item = textItem(slice, textCount);
          textCount += 1;
          // Drop empty trailing TextDones when a non-empty one exists
          // in the same bubble. Without this, the server's empty
          // trailing message item would render as a blank bubble line.
          // textItem() always returns a `text` kind for text-block runs,
          // but TS doesn't narrow on the helper's return type — assert.
          if (item.kind !== "text") continue;
          if (!(item.text === "" && item.final && hasNonEmptyTextDone)) {
            items.push(item);
          }
          chunkStart = k + 1;
        }
      }
      if (chunkStart < run.length) {
        items.push(textItem(run.slice(chunkStart), textCount));
        textCount += 1;
      }
      continue;
    }

    // Group consecutive reasoning blocks into one reasoning run.
    if (REASONING_BLOCK_TYPES.has(b.type)) {
      const start = i;
      while (i < blocks.length && REASONING_BLOCK_TYPES.has(blocks[i]!.type)) i += 1;
      items.push(reasoningItem(blocks.slice(start, i)));
      continue;
    }

    if (b.type === "tool_group") {
      // Each tool_group can contain multiple ToolExecutions today (the
      // reducer only ever emits one per group, but the schema permits
      // many — preserve that shape).
      for (const ex of b.executions) {
        const item = toolItem(
          ex,
          b.ctx.itemId,
          b.ctx.timestamp,
          // Rid-scoped lookup: a reused callId can't adopt another turn's output.
          crossBubbleResults.get(`${b.ctx.responseId}:${ex.callId}`),
          lifecycle,
          liveToolCallIds.has(ex.callId),
        );
        // A journal write the chat marks with a task or plan line gets no row of its own.
        if (repeatsTaskMarker(ex.name, item.output, item.state === "input-available")) continue;
        items.push(item);
      }
      i += 1;
      continue;
    }

    if (isSubagentActivityBlock(b)) {
      const turnElapsedS = taskMarkerElapsedS(turnWork, b);
      items.push({
        kind: "subagent_activity",
        itemId: b.ctx.itemId,
        data: b.data,
        ...(turnElapsedS !== undefined ? { turnElapsedS } : {}),
      });
      i += 1;
      continue;
    }

    if (b.type === "native_tool") {
      items.push({
        kind: "native_tool",
        itemId: b.ctx.itemId,
        toolType: b.toolType,
        label: b.label,
        data: b.data,
      });
      i += 1;
      continue;
    }

    if (b.type === "slash_command") {
      items.push({
        kind: "slash_command",
        itemId: b.ctx.itemId,
        slashKind: b.kind,
        name: b.name,
        arguments: b.arguments,
        output: b.output,
      });
      i += 1;
      continue;
    }

    if (b.type === "terminal_command") {
      items.push({
        kind: "terminal_command",
        itemId: b.ctx.itemId,
        terminalKind: b.kind,
        input: b.input,
        stdout: b.stdout,
        stderr: b.stderr,
      });
      i += 1;
      continue;
    }

    if (b.type === "policy_denied") {
      items.push({
        kind: "policy_denied",
        itemId: b.ctx.itemId,
        reason: b.reason,
        phase: b.phase,
      });
      i += 1;
      continue;
    }

    if (b.type === "error") {
      const relatedErrors: RelatedRenderError[] = [];
      i += 1;
      while (i < blocks.length) {
        const next = blocks[i]!;
        if (next.type !== "error" || !errorsShareCausalBoundary(b, next)) break;
        relatedErrors.push(errorDetails(next));
        i += 1;
      }
      items.push({
        kind: "error",
        ...errorDetails(b),
        ...(relatedErrors.length > 0 ? { relatedErrors } : {}),
      });
      continue;
    }

    if (b.type === "retry") {
      items.push({
        kind: "retry",
        itemId: b.ctx.itemId,
        source: b.source,
        attempt: b.attempt,
        maxAttempts: b.maxAttempts,
        delaySeconds: b.delaySeconds,
        ...(b.toolName ? { toolName: b.toolName } : {}),
        ...(b.errorCode ? { errorCode: b.errorCode } : {}),
        ...(b.errorMessage ? { errorMessage: b.errorMessage } : {}),
      });
      i += 1;
      continue;
    }

    if (b.type === "elicitation") {
      items.push({
        kind: "elicitation",
        ...(b.nativeDelivery ? { nativeDelivery: b.nativeDelivery } : {}),
        itemId: b.ctx.itemId,
        elicitationId: b.elicitationId,
        targetSessionId: b.targetSessionId,
        message: b.message,
        phase: b.phase,
        policyName: b.policyName,
        contentPreview: b.contentPreview,
        requestedSchema: b.requestedSchema,
        url: b.url,
        status: b.status,
        response: b.response,
        ...(b.sendFailure ? { sendFailure: b.sendFailure } : {}),
        askUserQuestion: b.askUserQuestion,
        exitPlanMode: b.exitPlanMode,
        fileEdit: b.fileEdit,
        cwd: b.cwd,
        codexCommand: b.codexCommand,
        allowAllEdits: b.allowAllEdits,
        allowAutoMode: b.allowAutoMode,
        permissionDirectories: b.permissionDirectories,
        rememberScope: b.rememberScope,
        codexPersistModes: b.codexPersistModes,
        agyPermission: b.agyPermission,
      });
      i += 1;
      continue;
    }

    // Defensive default — shouldn't fire because every block type is
    // handled above. If we ever add a new block type to `blocks.ts`
    // without updating this file, surface it visibly so future-us
    // notices instead of silently dropping data.
    i += 1;
  }

  return items;
}

function trailingLiveToolCallIds(
  blocks: AnyBlock[],
  lifecycle: ActiveResponse["state"],
  sessionLive = false,
): Set<string> {
  const callIds = new Set<string>();
  // Spin the trailing tool phase when EITHER this bubble is the streaming
  // `activeResponse` (in-process harnesses) OR the session is running and this
  // is its newest turn (`sessionLive`, for claude-native, whose liveness lives
  // in `sessionStatus`). A settled turn — reloaded history, a finished or
  // cancelled turn, a dead harness whose session reads idle — passes neither,
  // so a result-less tool still resolves to `no-output`, never a perpetual
  // spinner.
  if (lifecycle !== "streaming" && !sessionLive) return callIds;

  for (let i = blocks.length - 1; i >= 0; i -= 1) {
    const b = blocks[i]!;
    if (b.type === "tool_result") continue;
    if (b.type === "native_tool") continue;
    if (b.type !== "tool_group") break;
    for (const ex of b.executions) {
      callIds.add(ex.callId);
    }
  }
  return callIds;
}

function textItem(run: AnyBlock[], ordinal: number): RenderItem {
  // Prefer the canonical fullText from text_done if present; otherwise
  // concatenate the text_chunks. Use the text_done's itemId for keys
  // when available.
  const streamed = run.some(arrivedLive) ? { streamKey: `text#${ordinal}` } : {};
  for (let i = run.length - 1; i >= 0; i -= 1) {
    const b = run[i]!;
    if (b.type === "text_done") {
      return {
        kind: "text",
        itemId: b.ctx.itemId,
        text: b.fullText,
        final: true,
        ...streamed,
        ...(b.previewInterrupted ? { previewInterrupted: true } : {}),
        ...(b.phase !== undefined ? { phase: b.phase } : {}),
      };
    }
  }
  const text = run
    .filter((b) => b.type === "text_chunk")
    .map((b) => (b as Extract<AnyBlock, { type: "text_chunk" }>).text)
    .join("");
  return { kind: "text", itemId: null, text, final: false, ...streamed };
}

function reasoningItem(run: AnyBlock[]): RenderItem {
  // Duration: span between the first and last block in the reasoning
  // run. Blocks carry monotonic timestamps from `performance.now()`.
  // Historical blocks (from `itemsToBlocks`) have `timestamp = 0`, so
  // the diff is 0 there — surface as undefined so the renderer hides
  // the number.
  const first = run[0];
  const last = run[run.length - 1];
  const duration =
    first && last && first.ctx.timestamp > 0 && last.ctx.timestamp > first.ctx.timestamp
      ? last.ctx.timestamp - first.ctx.timestamp
      : undefined;

  // If chunks are present, concatenate them. Otherwise fall back to a
  // closed reasoning_block's reasoningText / summaryText.
  const chunkText = run
    .filter((b) => b.type === "reasoning_chunk")
    .map((b) => (b as Extract<AnyBlock, { type: "reasoning_chunk" }>).text)
    .join("");
  if (chunkText.length > 0) {
    return { kind: "reasoning", itemId: null, text: chunkText, duration };
  }
  for (let i = run.length - 1; i >= 0; i -= 1) {
    const b = run[i]!;
    if (b.type === "reasoning_block") {
      const parts = [b.reasoningText, b.summaryText].filter((s) => s.length > 0);
      return {
        kind: "reasoning",
        itemId: null,
        text: parts.join("\n\n"),
        duration,
      };
    }
  }
  // reasoning_start with nothing else — empty section.
  return { kind: "reasoning", itemId: null, text: "", duration };
}

function toolItem(
  execution: ToolExecution,
  itemId: string | null,
  startedAtTimestamp: number,
  result: ToolResultBlock | undefined,
  lifecycle: ActiveResponse["state"],
  isLiveToolCall: boolean,
): Extract<RenderItem, { kind: "tool" }> {
  const output = result?.output ?? execution.output ?? null;
  const startedAt = startedAtTimestamp > 0 ? startedAtTimestamp : null;
  const duration =
    result !== undefined && startedAt !== null && result.ctx.timestamp >= startedAt
      ? result.ctx.timestamp - startedAt
      : undefined;

  let state: ToolState;
  if (output !== null) {
    state = "output-available";
  } else if (lifecycle === "failed") {
    state = "output-error";
  } else if (lifecycle === "cancelled") {
    state = "cancelled";
  } else if (isLiveToolCall) {
    // The streaming turn is currently parked in a trailing tool phase.
    // Older result-less tools in the same turn should not inherit this
    // spinner once later text/reasoning/tool phases have appeared.
    state = "input-available";
  } else {
    // Terminal turn (completed/incomplete) with no result: never spin.
    state = "no-output";
  }

  return { kind: "tool", itemId, execution, output, state, startedAt, duration };
}

/** Same keys, each value strictly equal. */
function shallowEqual(a: Record<string, unknown>, b: Record<string, unknown>): boolean {
  const keys = Object.keys(a);
  if (keys.length !== Object.keys(b).length) return false;
  return keys.every((k) => a[k] === b[k]);
}

/**
 * `React.memo` comparator for bubbles: true when two bubbles render
 * identically, so an unchanged bubble skips re-rendering (and re-running
 * markdown + syntax highlighting) when a streaming delta rebuilds the list.
 *
 * `buildBubbles` reuses the underlying block objects (text strings, tool
 * executions, user content arrays) across rebuilds, so primitive/reference
 * equality on each render-item field is sufficient — only the streaming
 * bubble's growing items differ, so it alone re-renders.
 */
export function bubblesEqual(a: Bubble, b: Bubble): boolean {
  if (a.kind !== b.kind) return false;
  if (a.kind === "assistant" && b.kind === "assistant") {
    if (
      a.stableId !== b.stableId ||
      a.lifecycle !== b.lifecycle ||
      a.error !== b.error ||
      // Render-affecting timestamp — must stay visible to the memo like
      // the user branch's `createdAtS` comparison below.
      a.createdAtS !== b.createdAtS ||
      // Flips when a later bubble continues this turn — the fold depends on it.
      Boolean(a.continued) !== Boolean(b.continued) ||
      // Opens an interjected response's process fold on first render.
      Boolean(a.defaultExpanded) !== Boolean(b.defaultExpanded)
    ) {
      return false;
    }
    if (a.items.length !== b.items.length) return false;
    return a.items.every((item, i) =>
      shallowEqual(
        item as unknown as Record<string, unknown>,
        b.items[i] as unknown as Record<string, unknown>,
      ),
    );
  }
  if (a.kind === "user" && b.kind === "user") {
    if (
      a.itemId !== b.itemId ||
      Boolean(a.pending) !== Boolean(b.pending) ||
      Boolean(a.awaitingAgent) !== Boolean(b.awaitingAgent) ||
      Boolean(a.stillSending) !== Boolean(b.stillSending) ||
      Boolean(a.accepted) !== Boolean(b.accepted) ||
      Boolean(a.waiting) !== Boolean(b.waiting) ||
      Boolean(a.undelivered) !== Boolean(b.undelivered) ||
      a.createdBy !== b.createdBy ||
      a.createdAtS !== b.createdAtS ||
      a.stableKey !== b.stableKey ||
      a.uploadFailure?.fileId !== b.uploadFailure?.fileId ||
      a.uploadFailure?.message !== b.uploadFailure?.message ||
      a.rateLimited?.resendAt !== b.rateLimited?.resendAt ||
      a.rateLimited?.refused !== b.rateLimited?.refused ||
      a.rateLimited?.waitsForRetry !== b.rateLimited?.waitsForRetry ||
      a.rateLimited?.failed !== b.rateLimited?.failed ||
      a.shellCommand !== b.shellCommand ||
      a.origin !== b.origin ||
      a.content.length !== b.content.length
    )
      return false;
    return a.content.every((block, i) => block === b.content[i]);
  }
  if (
    (a.kind === "compaction" && b.kind === "compaction") ||
    (a.kind === "compaction_loading" && b.kind === "compaction_loading")
  ) {
    return a.itemId === b.itemId;
  }
  if (a.kind === "routing_decision" && b.kind === "routing_decision") {
    // Verdict fields are immutable per item, so the id alone identifies it.
    return a.itemId === b.itemId;
  }
  if (a.kind === "subagent_activity" && b.kind === "subagent_activity") {
    return a.itemId === b.itemId && a.data === b.data;
  }
  return false;
}

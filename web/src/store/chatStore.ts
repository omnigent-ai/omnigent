// Module-scope Zustand store for the active chat session.
//
// The streaming state lives outside the React tree so it survives
// component remounts, route changes, and any UI shuffling. The
// session SSE stream is the source of truth — `switchTo` owns its
// lifecycle, opening `GET /v1/sessions/{id}/stream` on bind and
// pumping events into `state.blocks` via the BlockStream reducer.
// `send` POSTs a single event to the session; the open stream
// delivers the response.
//
// Data model:
//   - `blocks: AnyBlock[]` — committed history + streaming output.
//     The renderer walks this. Bind hydration prepends the committed
//     item history; the live pump appends stream-delivered blocks at
//     the end. Dedupe by `ctx.itemId` so stream-delivered persisted
//     items don't double-render alongside hydrated ones.
//   - `pendingUserMessages` — user inputs that have been POSTed but
//     not yet observed via `session.input.consumed`. Held off `blocks`
//     so streaming output from a prior turn can append cleanly at the
//     end without needing special positional logic. The renderer
//     displays them as user bubbles after the `blocks`-derived ones,
//     and they migrate into `blocks` (plain append) the moment their
//     `session.input.consumed` event arrives.
//
// Actions:
//   send(text, agentId, opts)
//     POSTs `{type: "message", ...}` to /events. The server returns
//     the persisted item id synchronously; we push it onto
//     `pendingUserMessages` so the bubble renders immediately. For a
//     brand-new session, we first createSession + bindStream, then
//     navigate via opts.onConversationCreated, then post. For an
//     existing session whose stream has died (idle proxy disconnect),
//     we rebind before posting so the response events aren't published
//     into an empty subscriber set.
//   stop()
//     POSTs `{type: "interrupt"}` to /events. The local stream
//     stays open; the server emits `session.interrupted` and
//     `response.incomplete` which the pump handles.
//   switchTo(convId)
//     Single owner of stream-bind. Aborts the prior stream, resets
//     state, then for non-null `convId` opens the new session's
//     stream, fetches the items snapshot, and merges into blocks
//     deduping by item id.

import { startVisibleInterval } from "@/lib/visibleInterval";
import { isSupersededWrite } from "@/lib/supersededWrite";
import { getCachedServerInfo, reducedUiPollingEnabled } from "@/lib/capabilities";
import type { InfiniteData, QueryClient } from "@tanstack/react-query";
import { create } from "zustand";
import type {
  AnyBlock,
  ElicitationBlock,
  ErrorBlock,
  MessageContentBlock,
  ReasoningStartBlock,
  TextDone,
  ToolGroup,
  UserMessageBlock,
} from "@/lib/blocks";
import { userInputElicitationKey } from "@/lib/askUserQuestion";
import { type ApprovalSendFailure, approvalSendFailureReason } from "@/lib/approvalSendFailure";
import { clearAskUserQuestionDraft } from "@/lib/askUserQuestionDrafts";
import {
  itemIdsShownBy,
  LIVE_ITEM_PREFIX,
  orderedTranscriptItemIds,
  PENDING_FILE_PREFIX,
  structuredErrorFields,
} from "@/lib/blocks";
import { BlockStream } from "@/lib/blockStream";
import { itemsToBlocks } from "@/lib/itemsToBlocks";
import {
  isMessageItem,
  isTerminalCommandItem,
  type ConversationItem,
  type MessageItem,
} from "@/lib/conversationItems";
import { buildBubbles } from "@/lib/renderItems";
import { emitBrowserActionRequest } from "@/lib/browserActionBus";
import {
  acknowledgeLocalElicitationResolution,
  affectedSessionIds,
  beginLocalElicitationResolution,
  cancelLocalElicitationResolution,
} from "@/lib/localElicitationResolutions";
import { emitUiOpenFile } from "@/lib/uiFileRequests";
import {
  ApiError,
  approve as approveElicitation,
  bindOnlyOnlineRunner,
  createSession,
  getSessionSlim,
  getSessionUsage,
  fetchSessionItemsPage,
  HOST_OFFLINE_CODE,
  INITIAL_WINDOW_ITEMS,
  SANDBOX_STARTING_CODE,
  interrupt as interruptSession,
  OLDER_HISTORY_PAGE_ITEMS,
  openSessionStream,
  postEvent,
  rewindSession,
  type RewindAttachment,
  SIGN_IN_EXPIRED_CODE,
  type SessionItemsPage,
  updateSession,
} from "@/lib/sessionsApi";
import { runSessionTimerMutation, stopSupersededSessionLoop } from "@/lib/sessionTimersApi";
import { isStaleCursorError } from "@/lib/staleCursor";
import type {
  McpServerStartup,
  SessionInputConsumedEvent,
  TerminalCommandEvent,
  SessionViewer,
  StreamEvent,
} from "@/lib/events";
import { createPresenceIdleTracker } from "@/lib/presenceIdle";
import { randomUUID } from "@/lib/randomUUID";
import { provesNotDelivered } from "@/lib/sendRefusal";
import { awaitReconnectDelay } from "@/lib/reconnectBackoff";
import { RATE_LIMIT_BASE_MS, rateLimitWaitMs } from "@/lib/throttleWindow";
import {
  SpliceableSseBody,
  SseFrameReader,
  parseStreamPosition,
  type StreamPosition,
} from "@/lib/streamHandoff";
import { describeSendFailure } from "@/lib/sendFailure";
import { HOST_HOLD_RECHECK_MS, hostHoldRelease } from "@/lib/hostHeldSends";
import {
  RATE_LIMITED_WAIT_MAX_MS,
  rateLimitedRetryAt,
  type RateLimitedRetries,
} from "@/lib/rateLimitedRetry";
import { isRetryableRequestError, queryRetryDelay } from "@/lib/queryRetry";
import { conversationRegistry, type ConversationEntry } from "./conversationRegistry";
import type { LaunchNote } from "./launchNotes";
import {
  createInitialConversationState,
  hasUnsentWorkToCarry,
  isConversationStateKey,
  unsentWorkOf,
} from "./conversationState";
import { fetchConversationSnapshot } from "./conversationSnapshot";
import { getStreamSlotManager, type StreamSlot } from "./streamSlots";
import {
  SSE_STALL_TIMEOUT_MS,
  parseEvent,
  parseSseStream,
  withStallGuard,
  type SseStreamResult,
} from "@/lib/sse";
import { clearSseLog, pushSseEvent } from "@/lib/sseEventLog";
import {
  childSessionsQueryKey,
  refreshChildSessions,
  type ChildSessionInfo,
} from "@/hooks/useChildSessions";
import { applyJournalEntry } from "@/hooks/useSessionJournal";
import { isFirstPlan } from "@/lib/sessionJournal";
import { showTasksTabBesideChat } from "@/store/sessionTasksActions";
import { notePlanStopReceipt, supersedePlanStop } from "@/store/planStops";
import { noteSessionStreamClosed, noteSessionStreamOpen } from "@/lib/sessionStreamSignals";
import { invalidateAgentCosts } from "@/hooks/useAgentCosts";
import { sessionItemsQueryKey } from "@/hooks/useSessionItems";
import type { Conversation, ConversationsPage } from "@/hooks/useConversations";
import {
  filtersFromConversationQueryKey,
  insertNewRowsIntoPages,
  markRecentlyCreated,
  overlayTitleIntoCaches,
  PROJECT_LABEL_KEY,
  removeIdsFromPages,
  type ConversationsInfiniteData,
} from "@/lib/sessionListCache";
import { recordOptimisticTitle } from "@/lib/optimisticTitles";
import {
  getSessionDraft,
  sessionDraftRevision,
  sessionDraftWasWritten,
  setSessionDraft,
  type SessionDraft,
} from "@/lib/sessionDrafts";
import {
  forgetUnsentSend,
  peekQueuedSends,
  peekUnsentSends,
  rememberQueuedSends,
  rememberUnsentSend,
} from "@/lib/unsentSends";
import {
  isSideChatCommand,
  sideChatSettingsMutationKey,
  SIDE_CHAT_SETTINGS_MUTATION,
  usesNativeSideChatFork,
  type SideChatModelSettings,
} from "@/lib/sideChat";
// Re-exported below so existing `@/store/chatStore` importers keep working; the
// pure helpers live in a leaf module so low-level session hooks can gate on temp
// ids without an import cycle back to the store.
import { isTempConvId, newTempConversation } from "@/lib/tempConversationId";
import { useTerminalActivityStore } from "./terminalActivity";
import {
  isClosedDuringLaunch,
  terminalInfoFromResource,
  terminalsQueryKey,
  type TerminalInfo,
} from "@/lib/terminals";
import type {
  BackgroundTaskInfo,
  ContentBlock,
  ModelUsage,
  NativeModelOption,
  PendingInput,
  SandboxStatus,
  Session,
  SessionStatus,
} from "@/lib/types";
import { deleteSessionFile, downloadSessionFile, uploadFile } from "@/lib/filesApi";
import { attachmentFilename, attachmentKey } from "@/lib/attachments";
import {
  beginUploadProgress,
  endUploadProgress,
  reportUploadProgress,
  uploadProgressKey,
} from "./uploadProgress";
import { sendVerdictFromServer, snapshotRefusesSend } from "@/lib/userInputDelivery";
import type { ActiveResponse, UploadFailure } from "./types";
import { supportsEffortControl } from "@/lib/sessionCapabilities";
import { fetchHarnessCatalog, type HarnessCatalog } from "@/lib/agentLabels";
import { claudePermissionModeFromSession } from "@/lib/claudePermissionMode";
import { codexApprovalModeFromSession } from "@/lib/codexApprovalMode";
import { codexPlanModeFromSession, isCodexNativeSession } from "@/lib/codexPlanMode";
import {
  getCurrentAuthorId,
  getCurrentUserId,
  isSignInExpired,
  resolveSessionHost,
  subscribeIdentity,
} from "@/lib/identity";
import { isDatabricksWorkspace, isHostRoutingEnabled } from "@/lib/host";
// Routing-free emit primitive (not "@/lib/analytics", which pulls in useLocation
// and would form a routing↔store import cycle).
import { emitInteractionPhase, startTimedInteraction } from "@/lib/analyticsEmit";
import {
  markSessionCreated,
  onLiveBlock,
  onResponseEnd,
  onResponseStart,
} from "./interactionTelemetry";
import {
  beginSessionCreation,
  noteSessionCreatedHere,
  noteSessionCreationFailed,
  noteFirstInputAccepted,
} from "@/lib/sessionCreations";
import { getSessionHost, subscribeSessionHostChanges } from "@/lib/sessionHost";
import {
  isClaudeAgentMessageContent,
  isSystemUserContent,
  taskNotificationMarkerContent,
  withoutAttachedMarkers,
} from "@/lib/systemMessage";
import {
  isNativeTerminalSession as isNativeTerminalSessionFn,
  nativeCodingAgentForHarness,
} from "@/lib/nativeCodingAgents";
import {
  appendReplyDraft,
  restoreReplyDraft,
  serializeReplyDraft,
  snapshotReplyDraft,
  type ReplyQuote,
  type StoredReplyDraft,
} from "@/lib/replyDraft";
import { toast } from "sonner";

export interface SendOptions {
  /** Compact is a control event, not a user-message turn. */
  command?: "compact";
  /** Client-only quote provenance, retained if the composer needs to retry. */
  replyDraft?: StoredReplyDraft;
  /**
   * Fires synchronously after `createSession` returns for a brand-new
   * session (before the first message is posted). Callers use this
   * to navigate `/` → `/c/:newId`. ChatPage's URL effect calls
   * `switchTo(newId)`, which no-ops via the same-id guard because
   * `send` already set `conversationId` before the callback.
   */
  onConversationCreated?: (conversationId: string) => void;
  /**
   * Stable id to reuse for this send instead of generating a fresh one.
   * Set by ChatPage when retrying a `failedSendDraft` so the server-side
   * dedup recognises the retry and does not re-dispatch to the runner.
   */
  stableId?: string;
  /** Told the send's stable id as soon as it is chosen, so a caller can recognise its failure. */
  onStableId?: (stableId: string) => void;
  /**
   * Reuse the optimistic bubble already on the target entry (pushed by
   * `beginLocalConversation`) instead of pushing a fresh one, so the navigate-
   * first flow's POST doesn't duplicate the message the user already sees. Its
   * `content` is already set; `session.input.consumed` pops it FIFO as usual.
   */
  reusePendingTempId?: string;
  /**
   * Target session id, overriding the active `conversationId` — so the navigate-
   * first background POST lands on the created session even after the user moves
   * to another chat. Defaults to the active conversation.
   */
  pinnedConversationId?: string;
  /**
   * Failure handler that OWNS the send's error UX. When set, `send` reports the
   * failure here instead of its default surfacing (no error block appended, no
   * `failedSendDraft` restored) — for callers like a codex `/side` whose failure
   * belongs to their own surface (a toast + resetting the side-chat tab), not the
   * parent transcript/composer. The optimistic bubble is still rolled back and
   * status still settles.
   */
  onError?: (message: string, refused?: boolean) => void;
  /** Fires when policy denies the input, so a caller can tell denial from acceptance. */
  onDenied?: () => void;
  /**
   * Once aborted, a send still waiting to post, uploading, or awaiting its POST's answer
   * stops waiting and fails (through `onError`); a POST already out still runs.
   */
  signal?: AbortSignal;
  /** Fires when a POST still out as `signal` aborted is then accepted after all. */
  onAcceptedLate?: () => void;
  /**
   * Not the composer's message (the Browser design tools' outbox): the composer's retry state
   * and reload recovery are left alone, and `onError` fires only once the failure is known,
   * with `refused` when the server's answer shows the runner never got it.
   */
  external?: boolean;
  /** An external send resending one the server refused, so an item under its id proves nothing. */
  retriesRefused?: boolean;
  /**
   * A queued message's resends after 429s. With `onError` set, a 429 still holds
   * the send for an automatic resend only when this is given.
   */
  rateLimitRetries?: RateLimitedRetries & { order?: number };
  /** Epoch ms when a resend of a sandbox-held message stops waiting and fails. */
  sandboxStartDeadline?: number;
  /** Asked once uploads are done, just before posting: a reason given fails the send unposted. */
  beforePost?: () => Promise<string | null>;
  /**
   * A parked upload's Retry. Its message is not the composer's: the composer's restored-send
   * tracker stays as it is. A failure before the POST parks it again.
   */
  retryOfParkedUpload?: boolean;
  /** Resources a parked attempt created, which this Retry carries on as its own to delete. */
  inheritedUploads?: OwnedUpload[];
}

// Who hears of each send the runner takes, by its committed item's id and by the pending
// input it drained: the design outbox, whose sends' failures may turn out to have arrived.
const deliveredSendListeners = new Set<(id: string) => void>();

/** Hear of every send the runner takes (see `deliveredSendListeners`). */
export function onSendDelivered(listener: (id: string) => void): () => void {
  deliveredSendListeners.add(listener);
  return () => deliveredSendListeners.delete(listener);
}

/** `work`, or a rejection once `signal` aborts; the work itself runs on. */
function unlessAborted<T>(work: Promise<T>, signal: AbortSignal | undefined): Promise<T> {
  if (!signal) return work;
  if (signal.aborted) return Promise.reject(signal.reason);
  return new Promise<T>((resolve, reject) => {
    const onAbort = () => reject(signal.reason);
    signal.addEventListener("abort", onAbort, { once: true });
    void work.then(resolve, reject).finally(() => signal.removeEventListener("abort", onAbort));
  });
}

/**
 * A title-less conversation row for the sidebar cache (renders like a fresh
 * session). `provisional` marks the client-only `temp:` row so the sidebar
 * disables per-row mutations until it's rekeyed to the real id.
 */
export interface LocalConversationProject {
  id: string | null;
  name: string;
}

function makeConvRow(
  id: string,
  provisional = false,
  project?: LocalConversationProject,
): Conversation {
  const now = Math.floor(Date.now() / 1000);
  return {
    id,
    object: "conversation",
    title: null,
    created_at: now,
    updated_at: now,
    labels: project?.id === null ? { [PROJECT_LABEL_KEY]: project.name } : {},
    permission_level: null,
    ...(project?.id ? { project_id: project.id } : {}),
    ...(provisional ? { provisional: true } : {}),
  };
}

/** Upsert one row into every `["conversations", ...]` cache variant. */
function upsertConvRow(row: Conversation, removeId?: string): void {
  if (queryClient === null) return;
  const rowMap = new Map([[row.id, row]]);
  const removeSet = removeId ? new Set([removeId]) : null;
  for (const [key, data] of queryClient.getQueriesData<ConversationsInfiniteData>({
    queryKey: ["conversations"],
  })) {
    if (!data) continue;
    const base = removeSet ? (removeIdsFromPages(data, removeSet).data ?? data) : data;
    const { data: next } = insertNewRowsIntoPages(
      base,
      rowMap,
      filtersFromConversationQueryKey(key),
    );
    if (next !== data) queryClient.setQueryData(key, next);
  }
}

/**
 * Move the sidebar row from the temp id to the real one. `markRecentlyCreated`
 * keeps it in the first-page fetch until the search index catches up; the WS
 * `session_added` frame then finds it present and skips it (no duplicate).
 */
function rekeyConvRow(
  tempId: string,
  realId: string,
  text: string,
  project?: LocalConversationProject,
): void {
  if (queryClient === null) return;
  const realConv = makeConvRow(realId, false, project);
  recordOptimisticTitle(realId, text);
  markRecentlyCreated(realConv);
  upsertConvRow(realConv, tempId);
}

/** Drop the sidebar row for a temp id (on create failure). */
function removeConvRow(tempId: string): void {
  if (queryClient === null) return;
  const tempIds = new Set([tempId]);
  for (const [key, data] of queryClient.getQueriesData<ConversationsInfiniteData>({
    queryKey: ["conversations"],
  })) {
    const { data: next } = removeIdsFromPages(data, tempIds);
    if (next !== data) queryClient.setQueryData(key, next);
  }
}

/**
 * Start a client-only conversation synchronously, before `createSession` runs:
 * one temp id (`temp:*`) shared by the sidebar row, the registry entry, and the
 * URL; the optimistic first message pushed into the entry; made active so the
 * caller can `navigate('/c/<tempConvId>')` at once. `switchTo` paints it and
 * skips binding for a temp id; ChatPage suppresses server-scoped fetches for it.
 *
 * Returns the temp id + the bubble's `pendingMsgTempId` for
 * `hydrateLocalConversation`, or `null` with no query cache (tests).
 */
/**
 * The model/agent identity the optimistic conversation should show while
 * `createSession` is in flight. Every field mirrors the SAME normalized create
 * request the POST sends — NOT raw picker state — so the temp view matches the
 * session that binds. When cost-control routing is on the composer renders the
 * routing label over any model, so the model fields stay `null` there.
 */
export interface OptimisticSessionModel {
  /** The `model_override` the create POSTs, or `null` when none (default/routing). */
  modelOverride: string | null;
  /** The agent's resolved default model id, shown when there's no override. Omit
   *  to leave `llmModel` unset (composer reads "agent default"). */
  llmModel?: string | null;
  /** The `reasoning_effort` the create POSTs, or `null`. */
  reasoningEffort?: string | null;
  /** Normalized brain/session harness (e.g. `"claude-sdk"`), NOT the picker's
   *  `*-native` id. Omit when unknown; the composer tolerates a null harness. */
  harness?: string | null;
  /** Model context window, when known up front. Omit to leave unset. */
  contextWindow?: number | null;
  /** The `cost_control_mode_override` the create POSTs. `"on"` makes the
   *  composer render the routing label instead of a model. */
  costControlModeOverride?: "on" | "off" | null;
  /** The `subagent_routing_override` the create POSTs, when set. */
  subagentRoutingOverride?: "on" | "off" | null;
  /** Bound agent identity for the composer, when resolved. */
  boundAgentId?: string | null;
  boundAgentName?: string | null;
  /** Selected host id, so the temp composer can evaluate routing's per-family
   *  gateway guard against the real chosen host during the pre-session window. */
  hostId?: string | null;
}

export function beginLocalConversation(
  text: string,
  files: File[] | undefined,
  provisional = newTempConversation(),
  project?: LocalConversationProject,
  model?: OptimisticSessionModel,
): { tempConvId: string; pendingMsgTempId: string; createToken: string } | null {
  if (queryClient === null) return null;
  const { id: tempConvId, token: createToken } = provisional;
  pendingSeq += 1;
  const pendingMsgTempId = `pend_${pendingSeq}`;

  // Sidebar row under the same id the URL shows.
  recordOptimisticTitle(tempConvId, text);
  upsertConvRow(makeConvRow(tempConvId, true, project));

  const bubble = initialDraftBubble(pendingMsgTempId, text, files);

  // Seed the model/agent identity so the optimistic composer shows the selected
  // model (with the caller's pending spinner) instead of the previous session's
  // or a blank one. Every field mirrors the normalized create request; when
  // cost-control routing is on the composer renders the routing label over any
  // model, so a routing create simply leaves the model fields null.
  const modelSeed: Partial<ConversationState> =
    model === undefined
      ? {}
      : {
          sessionModelOverride: model.modelOverride,
          sessionModelSeeded: true,
          sessionReasoningEffort: model.reasoningEffort ?? null,
          boundAgentId: model.boundAgentId ?? null,
          boundAgentName: model.boundAgentName ?? null,
          sessionHostId: model.hostId ?? null,
          ...(model.llmModel !== undefined ? { llmModel: model.llmModel } : {}),
          ...(model.harness !== undefined ? { sessionHarness: model.harness } : {}),
          ...(model.contextWindow !== undefined ? { contextWindow: model.contextWindow } : {}),
          ...(model.costControlModeOverride !== undefined
            ? { costControlModeOverride: model.costControlModeOverride }
            : {}),
          ...(model.subagentRoutingOverride !== undefined
            ? { subagentRoutingOverride: model.subagentRoutingOverride }
            : {}),
        };

  const entry = conversationRegistry.acquire(tempConvId);
  entry.setState({
    ...modelSeed,
    pendingUserMessages: [bubble],
    loadingConversation: false,
    status: "streaming",
  });
  useChatStore.setState({ conversationId: tempConvId });
  conversationRegistry.setActive(tempConvId);
  mirrorActiveEntry();
  return { tempConvId, pendingMsgTempId, createToken };
}

/** A first message's optimistic bubble, held on screen until the message is sent. */
function initialDraftBubble(
  tempId: string,
  text: string,
  files: File[] | undefined,
): PendingUserMessage {
  const fileBlocks: MessageContentBlock[] = (files ?? []).map((file) => {
    const filename = file.name || "image.png";
    const fileId = `pending:${attachmentKey(file)}`;
    return file.type.startsWith("image/")
      ? { type: "input_image" as const, file_id: fileId, filename }
      : { type: "input_file" as const, file_id: fileId, filename };
  });
  const content: MessageContentBlock[] = [
    ...fileBlocks,
    ...(text.trim() ? [{ type: "input_text" as const, text }] : []),
  ];
  const selfAuthor = getCurrentAuthorId();
  return {
    tempId,
    content,
    initialDraft: { text, files: files ?? [] },
    createdAtS: Math.floor(Date.now() / 1000),
    ...(selfAuthor !== null ? { author: selfAuthor } : {}),
  };
}

/** Whether a temporary conversation still owns its unsent first message. */
export function hasPendingLocalMessage(tempConvId: string): boolean {
  const state = conversationRegistry.peek(tempConvId)?.getState();
  return state !== undefined && holdsInitialDraft(state);
}

/** Whether a first message is still held for startup; nothing queued may overtake it. */
export function holdsInitialDraft(state: Pick<ConversationState, "pendingUserMessages">): boolean {
  return state.pendingUserMessages.some((message) => message.initialDraft !== undefined);
}

/** Keep a conversation's queued messages from sending until the user retries each one. */
function suspendQueuedMessages(conversationId: string): void {
  setActive((s) => ({
    queuedMessages: s.queuedMessages.map((m) =>
      m.conversationId === conversationId ? { ...m, requiresRetry: true } : m,
    ),
  }));
}

/**
 * Hydrate a client-only conversation onto its real server id once
 * `createSession` returns: rekey the registry entry (carrying the optimistic
 * bubble), the send chain, and the sidebar row from `tempConvId` to `realId`;
 * flip the store + URL when still viewing it; then bind the stream and send
 * the first message unless the create already accepted it durably.
 *
 * Navigate-away safe: the registry/chain/sidebar rekey is id-addressed and
 * always runs. The store flip + `navigate` run ONLY when still on `tempConvId`,
 * so a background create can't yank a user who has moved to another chat.
 */
export function hydrateLocalConversation(
  tempConvId: string,
  realId: string,
  agentId: string,
  text: string,
  files: File[] | undefined,
  pendingMsgTempId: string,
  skill: { name: string; args: string } | null,
  navigate: (to: string, opts?: { replace?: boolean }) => void,
  isStillViewing: () => boolean = () => true,
  project?: LocalConversationProject,
  initialInputAccepted = false,
): void {
  const shouldSend = !initialInputAccepted && hasPendingLocalMessage(tempConvId);
  const restoredDraft = conversationRegistry.peek(tempConvId)?.getState().failedSendDraft;
  // Registry entry (carrying the optimistic bubble) + the sidebar row, both
  // id-addressed. Rekey the row BEFORE the caller's refetch so a lagging index
  // can't drop it. No send-chain migration: the composer is read-only for a temp
  // id, so no send is ever keyed under it — the hydrating `send` below enters
  // the chain under the real id directly.
  conversationRegistry.rekey(tempConvId, realId);
  rekeyConvRow(tempConvId, realId, text, project);
  if (restoredDraft) {
    setterFor(realId)({ failedSendDraft: { ...restoredDraft, conversationId: realId } });
  }

  const stillViewing = useChatStore.getState().conversationId === tempConvId && isStillViewing();
  if (stillViewing) {
    useChatStore.setState({ conversationId: realId });
    conversationRegistry.setActive(realId);
    mirrorActiveEntry();
    navigate(`/c/${realId}`, { replace: true });
  }

  if (!shouldSend) {
    if (initialInputAccepted) {
      setterFor(realId)((state) => ({
        startupPending: true,
        pendingUserMessages: state.pendingUserMessages.map((message) =>
          message.tempId === pendingMsgTempId
            ? { ...message, posted: true, initialDraft: undefined }
            : message,
        ),
      }));
    }
    // Stop may have restored the draft while the create request was in flight.
    const cancel =
      initialInputAccepted && restoredDraft ? interruptSession(realId) : Promise.resolve();
    void cancel
      .catch((err) => {
        const { code } = describeSendFailure(err);
        setterFor(realId)((state) => ({
          blocks: [
            ...state.blocks,
            makeClientErrorBlock("Couldn't cancel the saved first message. Try Stop again.", code),
          ],
        }));
      })
      .then(() => ensureBoundSession(agentId, useChatStore.getState, undefined, realId))
      .catch(() => {
        // bindStream records load failures on the conversation.
      });
    return;
  }

  const store = useChatStore.getState();
  if (skill !== null) {
    // Slash command: the server resolves the skill and emits its own receipt +
    // echo, which `sendSlashCommand` renders. Drop the plain-text placeholder
    // bubble so it isn't duplicated, and clear the create-window "streaming"
    // status (set by `beginLocalConversation`, no `sendLatchedAt`) so
    // `sendSlashCommand` arms its own latch and owns the failure-settle — else a
    // failed command would strand the conversation in "streaming" (see B1).
    setterFor(realId)((s) => ({
      pendingUserMessages: s.pendingUserMessages.filter((p) => p.tempId !== pendingMsgTempId),
      status: "idle",
      sendLatchedAt: null,
    }));
    void store.sendSlashCommand(skill.name, skill.args, agentId, { pinnedConversationId: realId });
    return;
  }
  // Plain message: reuse the bubble already on the entry. `send` →
  // `ensureBoundSession` (existing-session branch) binds the real stream (the
  // rekeyed entry has no live pump), so no explicit bind here.
  void store.send(text, agentId, files, {
    pinnedConversationId: realId,
    reusePendingTempId: pendingMsgTempId,
  });
}

/**
 * Discard a client-only conversation (create failed): drop the sidebar row and
 * the registry entry. Returns whether the discarded conversation was still the
 * one on screen, so the caller can navigate back to the landing route.
 */
export function removeLocalConversation(tempConvId: string): boolean {
  const wasViewing = useChatStore.getState().conversationId === tempConvId;
  removeConvRow(tempConvId);
  if (wasViewing) {
    // Reset the store to the landing state first (switchTo(null) does the full
    // mirrored-field reset), THEN release the entry.
    void useChatStore.getState().switchTo(null);
  }
  conversationRegistry.release(tempConvId);
  return wasViewing;
}

/**
 * A user message awaiting its `session.input.consumed` event.
 *
 * Inserted by `send` before the POST is awaited so the bubble renders
 * immediately, then matched FIFO by the consumed handler. FIFO works
 * here because client posts and server consumed events are both
 * strictly ordered within one session — we don't need to correlate by
 * itemId, which would force us to wait for the POST response and
 * miss any consumed event that races ahead of it.
 *
 * `tempId` is a client-only identifier used for two things: rollback
 * on POST failure (filter the array by tempId) and React keying of
 * the pending bubble. It is NOT the server-assigned item id — the
 * real id comes from the consumed event when we promote into `blocks`.
 */
export interface PendingUserMessage {
  tempId: string;
  origin?: string;
  /** Client submission identity, available before the POST response. */
  stableId?: string;
  content: MessageContentBlock[];
  /** Unsent draft awaiting session/model readiness, including unuploaded files. */
  initialDraft?: { text: string; files: File[] };
  /** Client epoch seconds stamped ONCE at send time — the optimistic
   *  bubble's display timestamp. Stamping here (not at render or
   *  promotion) keeps the shown time pinned to when the user hit send.
   *  Absent on snapshot-replayed entries (server carries no stamp). */
  createdAtS?: number;
  /** Author email for this pending message. Set at send time for fresh sends; set from the snapshot's created_by for replayed entries (which may differ from the current viewer). Used as fallback when session.input.consumed arrives without created_by (native-terminal path). */
  author?: string;
  /**
   * Whether this send's POST has settled (the server accepted it).
   * From that point the server can account for the message — a native
   * send is replayed by the snapshot's `pending_inputs` until its
   * round-trip commits it; a non-native send is already persisted — so
   * `switchTo` must NOT stash a posted bubble across navigation. A
   * stale client copy would resurrect a bubble the server has since
   * resolved (committed + consumed-event missed while away), which
   * nothing can ever clear: the stuck-forever pending message. Unset
   * on snapshot-replayed entries (they're already server-owned).
   */
  posted?: boolean;
  /** The send's POST has gone unanswered for {@link SEND_STILL_SENDING_AFTER_MS}. */
  stillSending?: boolean;
  /** Replayed from the snapshot's `pending_inputs`: the session accepted it, though this page didn't post it. */
  replayed?: boolean;
  /** Still pending after a turn-end edge, so the agent has not taken it yet. */
  outlivedTurn?: boolean;
  /**
   * The server's pending-input id from the accepted POST. The bubble keeps
   * `tempId` as its React key, so this is its only link to the entry a
   * receipt names. Snapshot-replayed entries carry that id as `tempId`.
   */
  pendingId?: string;
  /**
   * Sent to a native-terminal session while its turn was running. The vendor
   * agent reads such a message only after its current step (e.g. a running
   * tool call), so the bubble says so until `session.input.consumed` promotes
   * it. Unset on snapshot-replayed entries.
   */
  sentMidTurn?: boolean;
  /** Set on a send whose upload failed before posting; see `failedUploads`. */
  uploadFailure?: UploadFailure;
}

/**
 * A message the user submitted while the agent was busy. It is held
 * client-side — NOT yet POSTed — and shown in the docked queue strip above
 * the composer until the agent goes idle, when the head is flushed FIFO (one
 * per turn). This is the opposite of {@link PendingUserMessage}, which is
 * already POSTed and renders as an optimistic bubble in the transcript.
 *
 * In-memory only: a hard reload clears the queue, so `files` can be held
 * directly (no serialization concern).
 */
export interface QueuedMessage {
  /** Captured at enqueue time so background dispatch preserves the control. */
  command?: "compact";
  /** Client-only id, e.g. `q_1`. */
  queueId: string;
  /** Fully-assembled message text (mentions/quotes already applied). */
  text: string;
  replyDraft?: StoredReplyDraft;
  /** Attachments to send with the message. */
  files?: File[];
  /** Owning conversation, so a switch/idle only flushes its own queue. */
  conversationId: string;
  /**
   * Agent bound when the message was queued, so it flushes to the agent it was
   * composed for even if the binding changed meanwhile (e.g. a `/model` switch).
   * Falls back to the current `boundAgentId` when absent.
   */
  agentId?: string;
  /**
   * Stable 32-char hex id for this logical message submit. Generated once at
   * enqueue time and kept across retries so the server-side append is
   * idempotent — a re-post of the same message after a network failure does
   * not insert a duplicate conversation item. Optional for backward
   * compatibility with serialized queue state that predates this field.
   */
  stableId?: string;
  /** A failed send stays queued until the user explicitly retries or edits it. */
  requiresRetry?: boolean;
  /**
   * Held for the session's host: sent once it reconnects (or, with `sandboxStartDeadline`,
   * resent on a timer).
   */
  waitingForHost?: boolean;
  /**
   * Held while the sandbox starts: resent on a timer even if the host reads offline; fails
   * once `Date.now()` passes this (epoch ms).
   */
  sandboxStartDeadline?: number;
  /**
   * The server rate limited this message's send (429). Held until `resendAt`
   * (epoch ms; `null` once released), then sent again like any queued message.
   * `order` is when it was first refused, which keeps refused messages in order.
   * `failed`: a resend then failed for another reason, so it waits for Retry as an
   * ordinary failure, keeping its place.
   */
  rateLimit?: RateLimitedRetries & { resendAt: number | null; order: number; failed?: true };
  /**
   * Queued beside the session on screen (a side chat), whose composer takes no
   * text back after a reload.
   */
  offScreen?: boolean;
}

/**
 * A workspace path queued for the composer's "@"-mention chips. ``isDir``
 * marks a folder (delivered with a trailing ``/``); ``lineRange`` marks a
 * specific span of a file (delivered as ``path:start-end``), e.g. from the
 * file viewer's "Attach to agent" button.
 */
export interface ComposerAttachment {
  path: string;
  isDir: boolean;
  lineRange?: { start: number; end: number };
  /** Composer ``@`` token once tagged; unique across tagged files and sessions. */
  token?: string;
}

/**
 * Identity key for a composer attachment, used to dedup the queue and the
 * drained chips. Keyed on path + dir-ness + line range (not path alone) so a
 * whole-file attach and a partial-line attach of the same file — or two
 * distinct line ranges from the file viewer — remain separate, while an exact
 * re-attach is collapsed. The single source of truth for "same attachment?"
 * across the store queue, the drain effect, and ``attachMention``.
 */
export function composerAttachmentKey(a: ComposerAttachment): string {
  return `${a.path}|${a.isDir}|${a.lineRange ? `${a.lineRange.start}-${a.lineRange.end}` : ""}`;
}

/**
 * State owned by a SINGLE conversation.
 *
 * Every field here describes one conversation: its transcript, turn
 * lifecycle, binding, usage, and stream. Each lives on its own registry entry
 * (see `conversationRegistry`), projected onto the root store for whichever
 * conversation is on screen. A new field belongs here only if it still makes
 * sense for a conversation the user is NOT looking at.
 */
export interface ConversationState {
  /**
   * Flat block list (history + streaming). Renderer walks this.
   *
   * Terminal-observed (claude-native) live streaming inserts a
   * provisional `text_done` block keyed `live:<messageId>` at the
   * position its first chunk arrived, updated in place as chunks stream
   * and replaced by the authoritative item when it commits. Keeping the
   * preview in `blocks` (not a separate lane) is what makes a later
   * tool/elicitation card render below it. See `applyLiveDelta` and the
   * `text_done` branch of `pumpStreamEvents`.
   */
  blocks: AnyBlock[];
  /** Fetched item order, including items that do not produce blocks; live blocks extend it. */
  loadedItemIds: string[];
  /** User messages POSTed but not yet acked via session.input.consumed. */
  pendingUserMessages: PendingUserMessage[];
  /**
   * Sends whose upload failed before posting. Kept out of `pendingUserMessages`, so a
   * later message's consumed event can never pair with one. Each shows its failed
   * attachment with Retry and Remove until the user picks one.
   */
  failedUploads: PendingUserMessage[];
  /**
   * Recent shell mirrors and the bubbles they settled. Retaining both client
   * and server ids protects later inputs from duplicate or legacy receipts.
   */
  settledShellInputs: {
    itemId: string;
    tempId?: string;
    pendingId?: string;
    stableId?: string;
    contentKey?: string;
  }[];
  /**
   * Pending ids that command receipts named before any bubble here had adopted
   * them: a send still posting settles when its reply returns one of these.
   */
  settledCommandIds: string[];
  /** Lifecycle of the most recent send. `null` when idle pre-send. */
  activeResponse: ActiveResponse | null;
  /**
   * Response ids whose assistant bubbles should remain labelled cancelled.
   *
   * Native terminal integrations can persist a partial assistant message after
   * the active-response sidecar has moved on. Keeping this small durable list
   * lets the renderer label that persisted partial as interrupted by response
   * id instead of relying only on the transient `activeResponse`.
   */
  interruptedResponseIds: string[];
  status: "idle" | "streaming";
  /**
   * Server-side session status, driven by `session.status` SSE events.
   *
   * Distinct from `status` (which is a UI-local "is a send in flight"
   * flag): `sessionStatus` tracks whether the agent loop is actually
   * running on the server. Adds the `waiting` state — surfaces while
   * the parent agent loop is parked on the async-work drain
   * (background tools / sub-agents) — which the local `status` flag
   * cannot represent.
   *
   * Seeded from the snapshot on bind so a refresh on a running session
   * shows "Working…" immediately. Updated by `session.status` SSE events
   * for the rest of the session lifetime.
   */
  sessionStatus: SessionStatus;
  backgroundTaskCount: number;
  /**
   * Per-shell detail behind `backgroundTaskCount`, kept in lockstep with it,
   * so the UI can list each running background shell. Empty when none are
   * tracked (or an older runner reported only the count).
   */
  backgroundTasks: BackgroundTaskInfo[];
  /**
   * Background agents a finished claude-native turn left running, while
   * `sessionStatus` is `waiting`. The turn is over, so the composer sends right
   * away; the working indicator names these instead of shimmering. Empty
   * otherwise.
   */
  backgroundAgents: BackgroundTaskInfo[];
  /**
   * Why a still-`running` session is parked, e.g. "permission prompt".
   * Terminal-backed agents can block on a dialog the web UI does not
   * mirror, so the working indicator names it instead of shimmering with
   * no explanation. `null` whenever the session is not parked.
   */
  blockedOn: string | null;
  /** Whether this session's own stream last reported a running turn (a snapshot never sets it). */
  streamShowsRunning: boolean;
  /** Set while an Interrupt waits for the server to take it: the turn shows as stopping. */
  stopRequested: boolean;
  /**
   * Whether the active session is a native-terminal wrapper
   * (claude-native / codex-native), derived from the `omnigent.wrapper`
   * label on bind. Web messages on these sessions are NOT persisted at
   * POST time — they round-trip through the vendor TUI and reconcile via
   * the transcript forwarder's `session.input.consumed` event, which can
   * arrive AFTER a transient `idle`/`failed` status. The `session.status`
   * handler reads this to avoid clearing the optimistic bubble before its
   * consumed event lands (see that handler). `false` on `/`, before the
   * snapshot resolves, and for non-native sessions.
   */
  isNativeTerminalSession: boolean;
  /**
   * Whether this is a native-terminal wrapper whose model is chosen inside the
   * vendor TUI (qwen/goose/cursor/pi/opencode) rather than through an Omnigent
   * model picker. The composer status line hides its model/effort label for
   * these — Omnigent's bound `llmModel` is just an unused default (it would
   * otherwise read e.g. "claude-sonnet-4-6" on a Qwen session). claude-/codex-
   * native DO expose an Omnigent picker, so they keep the label. `false` on
   * `/`, before the snapshot resolves, and for non-native sessions.
   */
  nativeVendorOwnsModel: boolean;
  /**
   * Server-bound agent id for the active conversation, read from
   * `GET /v1/sessions/{id}.agent_id` during bind. `null` while the
   * snapshot is in flight, on `/`, or for legacy conversations that
   * pre-date the sessions API and have no agent binding.
   */
  boundAgentId: string | null;
  /**
   * Human-readable name of the bound agent, read from
   * `GET /v1/sessions/{id}.agent_name` during bind. `null` while the
   * snapshot is in flight, on `/`, or when the agent row is missing.
   */
  boundAgentName: string | null;
  /** True while `switchTo` is fetching session metadata and the first history page. */
  loadingConversation: boolean;
  /** Error from the snapshot fetch in `switchTo`, if any. */
  conversationLoadError: Error | null;
  /**
   * The active session's REAL model override (server ``model_override``):
   * what the next turn actually uses, ``null`` when none and the agent
   * ``llmModel`` default applies. Session-scoped: hydrated from the session
   * snapshot on bind and kept in sync on
   * ``setModel`` / terminal ``/model`` switches. The ``/model`` readout never
   * uses a cross-session preference as if it were an applied override.
   */
  sessionModelOverride: string | null;
  /**
   * This session's effective reasoning effort from the server's persisted
   * ``reasoning_effort``. ``null`` when the harness has no effort control or
   * none is set.
   *
   * Conversation-scoped for the same reason as ``sessionModelOverride``: two
   * live conversations can sit at different efforts, and a warm switch back
   * re-projects this rather than re-binding.
   */
  sessionReasoningEffort: string | null;
  sessionModelSeeded: boolean;
  /**
   * Selected host id seeded at optimistic create, so the temp composer can run
   * routing's per-family gateway guard against the real chosen host before the
   * server session (which then owns ``hostId``) exists. ``null`` when unknown.
   */
  sessionHostId: string | null;
  /**
   * Per-session cost-control switch for the active session: ``"on"``
   * activates the spec's configured cost-control mode, ``"off"``
   * disables cost control, ``null`` defers to the spec default.
   * Session-scoped: hydrated from the session snapshot on bind and written
   * through `setCostControlMode`.
   */
  costControlModeOverride: "on" | "off" | null;
  /**
   * Routing switch for the sub-agents the active session spawns: ``"on"``
   * routes them, and ``"off"`` runs them on the default model. ``null``
   * comes back for a session created before the switch became explicit and
   * reads the same as ``"off"``. Session-scoped: hydrated from the snapshot
   * on bind and written through `setSubagentRouting`.
   */
  subagentRoutingOverride: "on" | "off" | null;
  /**
   * Per-session Codex collaboration-mode flag. Hydrated from
   * ``omnigent.codex_native.collaboration_mode`` on bind and updated by the
   * web toggle or native Codex TUI events. False for non-Codex sessions.
   */
  codexPlanMode: boolean;
  /**
   * Permission mode of a running claude-native session, e.g. ``"auto"``.
   * Hydrated from ``omnigent.claude_native.permission_mode`` on bind
   * (falling back to the launch flag) and updated by the composer's mode
   * picker. Empty string when unknown — a non-Claude session, or a mode set
   * via ``permissions.defaultMode`` that never reaches the launch args. The
   * composer hides the picker rather than showing a guessed mode.
   */
  claudePermissionMode: string;
  /**
   * Approval mode of a running codex-native session, one of
   * ``"ask-for-approval"``, ``"approve-for-me"``, ``"full-access"``,
   * ``"read-only"`` (Codex's ``/permissions`` presets). Hydrated from the
   * ``omnigent.codex_native.approval_mode`` read-back label on bind (runtime
   * approval no longer rides launch args) and updated by the composer's picker
   * or a live ``session.codex_approval_mode`` event. Empty string when unknown
   * (non-codex session, or not yet observed).
   */
  codexApprovalMode: string;
  /**
   * True when older items exist before the loaded history window. Binds
   * hydrate only the most recent page (see `fetchSessionItemsPage`);
   * scroll-up `loadMoreHistory` pages older until this goes false.
   */
  hasMoreHistory: boolean;
  /** True while a `loadMoreHistory` fetch is in flight. */
  loadingMoreHistory: boolean;
  /**
   * The item id at the start of the current `blocks` history window —
   * used as the `before` cursor for the next `loadMoreHistory` page
   * fetch. `null` until the first snapshot is hydrated.
   */
  oldestItemId: string | null;
  /**
   * The text + attachments of a send that failed before the server took
   * ownership of it, handed back so the composer can restore them for a
   * retry. Without this the message is simply gone: `submit` clears the
   * composer optimistically, and a first message carried in from the
   * landing screen has already had its draft dropped and its pending
   * prompt destructively consumed — so an upload 415 or a runner 503 left
   * the user with an error and nothing to resend. The composer drains this
   * (matching on conversation id) and clears it.
   *
   * Single-slot: a second failure in the same session replaces the first's
   * retained draft (last failure wins). A send that fails before any session
   * id resolves isn't captured — there is no composer keyed to restore it
   * into — but the landing path binds a session first, so the reported flow
   * is covered.
   */
  failedSendDraft: {
    conversationId: string;
    text: string;
    files: File[];
    stableId?: string;
    replyDraft?: StoredReplyDraft;
    /**
     * The send is known refused (an error answer to the POST, a snapshot
     * rejection naming its item, or an unanswered untouched retry of such a
     * send): its persisted item cannot prove delivery; only a live
     * `session_input_consumed` can. `false` for a plain transport failure.
     */
    serverRefused?: boolean;
    /**
     * The POST got no answer and the follow-up verdict fetch failed too, so
     * the item in the transcript may predate the runner's verdict. The composer
     * restores the text regardless; the next live acknowledgement or snapshot
     * settles it (see `committedItemProvesDelivery`).
     */
    unsettled?: boolean;
    /**
     * Recovered from this tab's records when the session loaded. No other copy
     * is left, so the composer adds it after newer input instead of dropping it.
     */
    recovered?: boolean;
  } | null;
  /**
   * Stable id set by the failedSendDraft restore path so the next send()
   * call can reuse it instead of generating a fresh UUID, preventing a
   * duplicate dispatch on retry.
   */
  pendingRetryStableId: string | null;
  /**
   * A failed-send draft the composer has restored, kept until the send's fate
   * is known: a committed item under its `stable_id` proves the POST reached
   * the server, `delivered` flips true, and the composer drops the restored
   * text (see ChatPage's retraction effect). User edits win over the retraction.
   */
  restoredSendDraft: {
    conversationId: string;
    stableId: string;
    text: string;
    files: File[];
    replyDraft?: StoredReplyDraft;
    /** Carried over from `failedSendDraft.serverRefused`; see there. */
    serverRefused?: boolean;
    delivered: boolean;
    /**
     * Restored ahead of quotes added since the send: the first quote's text before it as the
     * restore left it, and as it was before. Delivery puts back `original` only while unchanged.
     */
    beforeQuotes?: { restored: string; original: string };
  } | null;
  /**
   * When a send last latched THIS conversation's `status` to "streaming", or
   * `null`. Conversation-scoped, not a module global, because `status` is now
   * per-conversation: two conversations can each hold a hung send, and a single
   * shared timestamp would let recovering one strand the other (its `status`
   * stays "streaming" but can no longer age out — see `sendLatchIsStranded`).
   * Lives on the entry so the timestamp and the `status` it guards always
   * travel together (adoption on new-chat, eviction, mirroring).
   */
  sendLatchedAt: number | null;
  /**
   * The `sendLatchedAt` a `running` status edge last arrived under. When it
   * matches the current latch, that send's turn was seen starting, so a
   * turn-end snapshot may settle the latch.
   */
  sendLatchSeenRunning: number | null;
  /**
   * LLM model identifier from the bound agent's spec for the active
   * session, e.g. ``"anthropic/claude-sonnet-4-6"``. Populated from
   * the session snapshot on bind; ``null`` before bind or when the
   * agent has no explicit model.
   */
  llmModel: string | null;
  /**
   * A model switch the harness has not confirmed yet: the requested model
   * from the moment the PATCH lands until the harness's own report
   * (``session.model``) or a ``model_change_not_applied`` error settles it.
   * Drives the composer's pending indicator; never display state for the
   * chip itself (the chip keeps showing ``llmModel`` — the truth).
   */
  pendingModelChange: string | null;
  /**
   * Effective brain harness for the active session (override-aware),
   * e.g. ``"claude-sdk"`` or ``"pi"``. Populated from the session
   * snapshot on bind; drives the composer pill's harness suffix.
   */
  sessionHarness: string | null;
  /**
   * Parent conversation whose `/side` command is waiting for its fork, or null.
   * Set when the command is sent and consumed by the next `session_created` on
   * that conversation, so only the user who typed `/side` is moved into it — a
   * background sub-agent spawn must never yank anyone.
   */
  awaitingSideChatFor: string | null;
  /**
   * The active session's sub-agent head name (e.g. `"gpt"`), or null for a
   * top-level session. Set from the snapshot on bind; lets a head sub-agent's
   * composer identity name the head rather than the bundle orchestrator.
   */
  subAgentName: string | null;
  /**
   * Context window size in tokens for the active session's model,
   * as looked up server-side. ``null`` before bind or when the
   * model is not in litellm's registry.
   */
  contextWindow: number | null;
  /**
   * Provider-reported input token count from the most recent
   * ``response.completed`` SSE event's ``usage.input_tokens``.
   * Authoritative (not an estimate). ``null`` until the first
   * completed response arrives in this session.
   */
  tokensUsed: number | null;
  /**
   * Cumulative session spend in USD, server-computed (the same total
   * the cost-budget policy gates on). Hydrated independently of the
   * session metadata and updated by ``session.usage`` SSE events.
   * ``null`` while unknown or unpriced, never a misleading ``$0.00``.
   */
  sessionCostUsd: number | null;
  /**
   * Per-model usage breakdown over the active session's subtree (itself +
   * sub-agents), keyed by raw harness model id. Hydrated separately on
   * bind and replaced wholesale by ``session.usage`` SSE events
   * that carry a per-model change (an event without it leaves the cached
   * map untouched). ``null`` until per-model usage is recorded. The
   * agent-info popover renders this directly; any aggregate view (total
   * tokens, total cost) is derived from this map on the frontend.
   */
  sessionUsageByModel: Record<string, ModelUsage> | null;
  /** True while this conversation's first separate usage read is in flight. */
  sessionUsageLoading: boolean;
  /**
   * Worktree branch checked out for the active session, surfaced in the
   * composer status line. Seeded from the session snapshot on bind
   * (stable per session). ``null`` before bind or when the session uses
   * no worktree.
   */
  gitBranch: string | null;
  /**
   * Current Claude Code todo list for `omnigent claude` sessions.
   * Populated from the session snapshot on bind and updated by
   * `session.todos` SSE events. Empty array for non-claude-native
   * sessions or before the first poll tick from the forwarder.
   */
  todos: {
    content: string;
    status: "pending" | "in_progress" | "completed";
    activeForm: string;
  }[];
  /** Runner-owned model picker rows for the active native session. */
  codexModelOptions: NativeModelOption[];
  /**
   * True while the runner is auto-creating the terminal for a
   * terminal-first session (claude-native / codex-native). Seeded from
   * the session snapshot's `terminal_pending` field on bind and
   * updated by `session.terminal_pending` SSE events. Drives the
   * spinner on the Terminal pill; once false, the UI relies purely on
   * whether a terminal resource exists. Always false for
   * non-terminal-first sessions.
   */
  terminalPending: boolean;
  /**
   * Epoch ms when this client last asked a host to launch a runner for the
   * open session outside the send path — today, a host switch. The runner
   * is coming up but nothing on the wire says so yet: the session is not
   * newly created, so the liveness startup grace doesn't apply, and no turn
   * is in flight, so it would otherwise read as idle `runner_asleep` and
   * show nothing at all. Feeds `useSessionLiveness` as a `starting` nudge
   * and self-expires after `STARTING_GRACE_S`. `null` when no such launch
   * is outstanding. Also stamped when the session's managed sandbox reports
   * `ready`: its runner is up, but its terminal is not created yet.
   */
  runnerLaunchedAt: number | null;
  /**
   * Users currently viewing this session (presence circles in the
   * chat header). Replaced wholesale by every `session.presence` SSE
   * event — the wire protocol is full-state, never deltas — and
   * seeded by the stream's snapshot-on-connect. Includes the current
   * user themself; display components filter self out. Reset on
   * `switchTo` so a stale list never bleeds across conversations.
   */
  viewers: SessionViewer[];
  /**
   * Managed-sandbox launch progress for the bound session. Seeded
   * from the session snapshot's `sandbox_status` field on bind and
   * updated by `session.sandbox_status` SSE events; a `ready` event
   * clears it back to `null`. Drives the provisioning indicator on
   * the session page. Always `null` for sessions without a managed
   * launch.
   */
  sandboxStatus: SandboxStatus | null;
  /**
   * The `action_required` details the user dismissed for this session's launch, or `null`.
   * Keeps the launch's banner hidden while it keeps asking for the same thing; a
   * `session.sandbox_status` event for any other stage clears it.
   */
  sandboxActionDismissed: string | null;
  /** Managed startup accepts sends durably before its first harness dispatch. */
  startupPending: boolean;
  /**
   * Saved startup messages the server never delivered (e.g. the sandbox host
   * didn't come online), from the snapshot's `failed_inputs`. Rendered as
   * "Not delivered" bubbles the user can start a new session from.
   */
  failedInputs: PendingInput[];
  /**
   * Native MCP startup progress, cleared when startup settles or live
   * assistant text arrives. Failures/cancellations stay in host diagnostics,
   * not the conversation. Null for harnesses that report no MCP startup.
   */
  mcpStartup: Record<string, McpServerStartup> | null;
  /**
   * Only native harnesses report MCP startup. Track launch pending separately
   * from the terminal pill so metadata cannot consume its rearm signal.
   */
  mcpStartupLaunch: { pending: boolean; dismissed: boolean };
  /**
   * Transient /btw sidechat overlay state (question + answer from `/btw`).
   * Set by `session_btw_sidechat` SSE events, cleared on Escape or dismiss.
   * Not persisted across page reloads. `null` when no overlay is open.
   */
  btwSidechat: { question: string; answer: string; truncated: boolean } | null;

  // Internal mutable bookkeeping. NOT meant to be subscribed to.
  abortController: AbortController | null;
  /**
   * Monotonic guard for the loaded history window. Bumped whenever the
   * window is reset (`switchTo`, `bindStream` hydration, the reconnect
   * re-hydrate fallback) so an in-flight window read (`loadMoreHistory`,
   * `reconcileOnReconnect` and its re-hydrate fallback) fetched against
   * a previous window is dropped instead of writing a stale page or
   * cursor into the new one.
   */
  historyGeneration: number;
}

/**
 * State that belongs to the APP, not to any one conversation.
 *
 * These fields describe the single active view (which conversation is on
 * screen, what its composer is holding). They stay on the root store when
 * per-conversation state moves out.
 */
/** One side chat's unsent composer contents. */
export interface SideChatComposerDraft {
  settings?: SideChatModelSettings;
  starting?: boolean;
  /** Focus the input once it accepts text; set by a `+` that opened the tab,
   *  consumed by the composer. */
  autoFocus?: boolean;
  quotes?: ReplyQuote[];
  text: string;
  files: File[];
}

/** The empty composer, shared so an absent entry keeps a stable identity (a
 *  fresh object per render would re-render every subscriber). */
export const EMPTY_SIDE_CHAT_COMPOSER: SideChatComposerDraft = { text: "", files: [] };

/** The composer entry a grid cell edits; a sub-agent tab of the same session has its own. */
export function gridCellComposerKey(sessionId: string): string {
  return `grid:${sessionId}`;
}

export interface AppChatState {
  /** The conversation currently on screen. `null` on `/`. */
  conversationId: string | null;
  /**
   * Set when a live `session.superseded` event asks the client to follow
   * the active conversation to another one (e.g. after a Claude `/clear`).
   * `ChatPage` observes this, navigates to `/c/<id>` (replacing history so
   * Back doesn't return to the cleared session), then clears it. Null when
   * no redirect is pending. The store can't call react-router directly, so
   * it hands the target to the page via this field. Live-only — a reload of
   * the old conversation renders the persisted notice instead.
   */
  redirectToConversationId: string | null;
  /**
   * The prompt `/rewind` returned for its new session's composer. The
   * composer can open before the rewind responds (the stream redirect may win),
   * so an open, untouched composer for that session takes it, then clears it.
   */
  rewindPrefill: (SessionDraft & { conversationId: string }) | null;
  /**
   * Side-chat child to open as a soft tab in the Workspace rail, or null.
   * `AppShell` observes it, opens/selects that child's side-chat tab on the
   * (still-active) main chat, and clears it — the user stays in the main
   * conversation, the side chat lives beside it. App-global (NOT
   * conversation-scoped) so a value set on the parent isn't lost to the entry
   * split. Set on the `/side` latch (`awaitingSideChatFor`) matching a
   * `session_created`; unlike the old flow there is no navigation.
   *
   * Carries `parentId` (the conversation the side chat belongs to) so the
   * matching parent's rail consumes it — a fork that resolves after the user
   * navigated to another conversation is NOT dropped into the wrong parent's
   * tabs.
   */
  sideChatToOpen: { childId: string; parentId: string } | null;
  /** Visible, writable side chat that receives selections from its parent. */
  sideChatSelectionTarget: { childId: string; parentId: string } | null;
  /**
   * Initial composer text for a freshly-opened side chat, keyed by its child
   * conversation id. Set when a generic `/side <question>` opens an empty side
   * chat (its own managed fork) so the typed question isn't lost — the side
   * chat's composer seeds from and consumes it on mount rather than firing a
   * turn at a runner that is still launching. App-global (the side chat lives in
   * the main chat's rail, not its own entry). Keyed by a `pending:` tab id, it is
   * instead the "Ask in side chat" selection that tab's composer quotes.
   */
  sideChatDrafts: Record<string, string>;
  /**
   * Unsent composer state per side-chat child id, retained across the pane's
   * unmounts (rail tab switch, breakpoint cross, drawer teardown). In-memory
   * only: `File` values aren't serializable.
   */
  sideChatComposers: Record<string, SideChatComposerDraft>;
  /**
   * Messages submitted while the agent is busy, held client-side (not yet
   * POSTed) and shown in the composer's queue strip. The head is flushed
   * FIFO — one per turn — when the session goes idle. In-memory only.
   *
   * One flat array across ALL conversations (each entry carries its
   * `conversationId`), so it is app-global rather than per-conversation:
   * `flushBackgroundQueues` drains conversations the user has navigated
   * away from.
   */
  queuedMessages: QueuedMessage[];
  /** Bubble that should pulse briefly (highlight on nav jump). */
  flashItemId: string | null;
  /**
   * Workspace files/folders queued to drop into the active composer's
   * "@"-mention chips from outside the composer — e.g. the file viewer's
   * "Attach to agent" button, which lives far from the composer in the tree.
   * The composer drains this on change and clears it.
   */
  pendingComposerAttachments: ComposerAttachment[];
  /**
   * True when this tab could not take an origin-wide stream slot for a
   * conversation it needed to open: every slot is held by other tabs and this
   * tab had no background stream of its own to reclaim. The active conversation
   * still opens (over budget), so the app keeps working; the banner warns the
   * user to close tabs. Cleared once this tab holds a slot again.
   */
  streamBudgetExceeded: boolean;
  /**
   * Whether the user dismissed the too-many-tabs banner for the CURRENT
   * over-budget episode. Reset when `streamBudgetExceeded` goes false→true, so a
   * fresh episode re-shows it rather than nagging within one episode.
   */
  streamBudgetBannerDismissed: boolean;
}

/** Actions exposed on the root store. */
export interface ChatActions {
  send: (text: string, agentId: string, files?: File[], opts?: SendOptions) => Promise<void>;
  clearSideChatToOpen: () => void;
  /** Open a side chat as a rail tab under `parentId`, optionally seeding its
   *  composer with `draft` so it isn't lost while the fork launches. */
  openSideChatWithDraft: (childSessionId: string, draft: string, parentId: string) => void;
  /** Clear a side chat's seeded composer draft (called after it's consumed). */
  clearSideChatDraft: (childSessionId: string) => void;
  /** Update one side chat's unsent composer state (text + attachments). */
  updateSideChatComposer: (
    childSessionId: string,
    mutate: (current: SideChatComposerDraft) => SideChatComposerDraft,
  ) => void;
  /** Ask a side chat's composer to take focus once it accepts text. */
  requestSideChatFocus: (childSessionId: string) => void;
  /** Drop a side chat's unsent composer state (sent, or the tab was closed). */
  clearSideChatComposer: (childSessionId: string) => void;
  /**
   * Queue a message client-side instead of POSTing it now, for a send made
   * while the agent is busy. The head is flushed automatically (FIFO, one per
   * turn) when the session next goes idle — see the `session_status` handler.
   * `conversationId` targets a live conversation beside the visible one (a side chat).
   * `waitingForHost` holds it until `releaseHostHeldMessages`, for a send made
   * while the session's host is offline.
   * `drainInStore` keeps an embedded composer's queue draining after unmount, even if active.
   * Returns the queued message's id, or `null` when it was sent or dropped instead.
   */
  enqueueMessage: (
    text: string,
    files?: File[],
    replyDraft?: StoredReplyDraft,
    conversationId?: string,
    opts?: { waitingForHost?: boolean; drainInStore?: boolean },
  ) => string | null;
  /** Let a conversation's messages held for an offline host flush again. */
  releaseHostHeldMessages: (conversationId: string) => void;
  /** Remove a queued message by id (the strip's per-row delete). */
  dequeueMessage: (queueId: string) => void;
  /**
   * Reorder a queued message within its own conversation (the strip's
   * drag-to-reorder). Moves `queueId` so it sits before `beforeQueueId`, or to
   * the end of its conversation's run when `beforeQueueId` is null. Only
   * reorders among the same conversation's messages — the flat `queuedMessages`
   * array interleaves conversations, so other conversations' entries keep their
   * absolute positions. No-op if the id isn't queued or the move is a no-op.
   */
  reorderQueuedMessage: (queueId: string, beforeQueueId: string | null) => void;
  /**
   * Send a queued message NOW instead of waiting for the idle flush (the
   * strip's per-row steer). Removes it from the queue and POSTs it: on an
   * SDK harness the server live-injects it into the running turn; the
   * optimistic bubble promotes on POST. No-op if the id isn't queued.
   */
  steerMessage: (queueId: string) => void;
  /**
   * Steer EVERY queued message of a conversation, in queue (FIFO) order, so the
   * whole backlog reaches the running turn now instead of draining one per
   * idle. Sends chain per conversation, so order is preserved. No-op when the
   * conversation has nothing queued or no agent to send to.
   */
  steerAllQueuedMessages: (conversationId: string) => void;
  /**
   * Stop the visible turn and send a queued message first, once the stop is taken (idle: now).
   * Does nothing while its queue is held or a stop is already pending.
   */
  interruptAndSendQueuedMessage: (queueId: string) => void;
  /**
   * Drop and return all queued messages for a conversation. Called when a
   * conversation is deleted so its queue can't linger in memory (it would never
   * flush — you can't be bound to a deleted session), or a side chat closes.
   */
  clearQueuedMessages: (conversationId: string) => QueuedMessage[];
  /** Put back messages taken by `clearQueuedMessages`, ahead of any queued since. */
  restoreQueuedMessages: (messages: QueuedMessage[]) => void;
  /**
   * Flush the queue head if the session is idle and ready. Level-triggered:
   * safe to call on any state change (idempotent — no-ops when busy, when the
   * queue is empty, or when the head isn't for the bound conversation). POSTing
   * the head starts a turn → the session goes busy → this no-ops until the next
   * idle, so the queue drains FIFO one per turn. Defaults to the visible conversation.
   */
  maybeFlushQueuedHead: (conversationId?: string) => void;
  /**
   * Flush queued messages for conversations OTHER than the active one, whose
   * status in the `["conversations"]` cache is idle. The active conversation is
   * owned by {@link maybeFlushQueuedHead}; this covers a queue whose session the
   * user has navigated away from (its SSE stream is gone, so it can't drain
   * itself). Sends one message per idle conversation per call: uploads any
   * attachments then posts via `postEvent` — the same two-phase sequence
   * send() runs (no active-session state touched, no optimistic bubble — it
   * re-hydrates on return). Level-triggered + idempotent; safe to over-fire.
   */
  flushBackgroundQueues: () => void;
  /**
   * Invoke a skill by posting a ``slash_command`` event — the same wire
   * shape the REPL sends. The server resolves the skill, persists the
   * visible receipt + hidden ``<skill>`` meta message, and forwards the
   * meta to the runner. Use this only for in-process harnesses;
   * native-terminal sessions (claude-native / codex-native) keep sending
   * plaintext so the vendor TUI loads the skill itself.
   *
   * :param name: Skill name without the leading ``/``, e.g. ``"grill-me"``.
   * :param args: Raw argument text typed after the command, ``""`` if none.
   */
  sendSlashCommand: (
    name: string,
    args: string,
    agentId: string,
    opts?: SendOptions,
  ) => Promise<void>;
  stop: () => void;
  switchTo: (conversationId: string | null) => Promise<void>;
  submitApproval: (
    elicitationId: string,
    action: "accept" | "decline" | "cancel",
    content?: Record<string, unknown>,
    meta?: Record<string, unknown>,
    // The conversation the elicitation belongs to. Omitted (undefined) targets
    // the active conversation; a side-chat approval card passes its child id so
    // the verdict resolves the CHILD's elicitation, not the main conversation's.
    conversationId?: string,
  ) => Promise<void>;
  /**
   * Set the effort of *sessionId*, or of the active session when omitted.
   * ``null`` clears the override.
   */
  setEffort: (effort: string | null, sessionId?: string) => Promise<void>;
  /**
   * Set the active session's model. For claude-native, the server also injects
   * ``/model`` into the tmux pane so the in-binary picker tracks the change.
   *
   * ``expectConfirmation`` marks the pick pending until the harness's own
   * report (or a not-applied error) settles it — pass it for sessions
   * whose chip renders the reported model (claude-/codex-native).
   * ``sessionId`` targets that session instead of the active one. Resolves
   * ``false`` when the pick didn't stick (a newer pick replaced it while it waited
   * out a rate limit, or the session isn't loaded), so a caller's follow-up steps
   * for it don't run.
   */
  setModel: (
    model: string | null,
    opts?: { expectConfirmation?: boolean; sessionId?: string },
  ) => Promise<boolean>;
  /**
   * Set the active session's cost-control switch — optimistic local
   * flip, then PATCH; the server's canonical value (or a rollback on
   * failure) settles the state. ``null`` clears back to the spec
   * default. Targets *sessionId* when given; otherwise no-ops when there is
   * no active conversation.
   */
  setCostControlMode: (mode: "on" | "off" | null, sessionId?: string) => Promise<void>;
  /**
   * Set the active session's sub-agent routing switch — optimistic local
   * write, then PATCH; the server's canonical value (or a rollback on
   * failure) settles the state. Two-state: ``"off"`` is the way back to
   * unrouted sub-agents. No-ops when there is no active conversation.
   */
  setSubagentRouting: (mode: "on" | "off") => Promise<void>;
  /**
   * Re-read the active session's routing switches (cost control + sub-agent
   * routing) from the server and apply them.
   *
   * Both are hydrated on bind only — no SSE event carries them and the
   * ``["session", id]`` query never goes stale — so a change made elsewhere
   * (another tab, the CLI, a collaborator) would otherwise stay invisible for
   * the life of the tab, and a control seeded from that stale state would show
   * a value the session no longer has. Callers re-read before showing the
   * switches. Best-effort: a failed fetch or a session switch mid-flight
   * leaves the current state alone.
   */
  refreshSessionOverrides: () => Promise<void>;
  /**
   * Toggle Codex Plan mode for the active session. No-ops when there is no
   * active conversation.
   */
  setCodexPlanMode: (enabled: boolean) => Promise<void>;
  /**
   * Switch a running claude-native session's permission mode (e.g. to
   * ``"auto"``). Rejects when the live TUI could not reach the mode, so
   * callers surface the error rather than assuming the switch landed.
   * Targets *sessionId* when given, else the active conversation (no-op without one).
   */
  setClaudePermissionMode: (mode: string, sessionId?: string) => Promise<void>;
  /**
   * Switch a running codex-native session's approval/sandbox mode (e.g. to
   * ``"full-access"``). Rejects when the live Codex thread could not accept the
   * update, so callers surface the error rather than assuming it landed.
   * Targets *sessionId* when given, else the active conversation (no-op without one).
   */
  setCodexApprovalMode: (mode: string, sessionId?: string) => Promise<void>;
  /**
   * Fetch the next page of older messages and prepend them to `blocks`.
   *
   * No-ops when `hasMoreHistory` is false, `loadingMoreHistory` is true,
   * or there is no active conversation / oldest-item cursor yet.
   */
  loadMoreHistory: (sessionId?: string) => Promise<void>;
  /** Flash a bubble briefly; rapid calls reschedule so the latest target wins. */
  flashUserMessage: (itemId: string) => void;
  /** Queue an "@"-mention chip into the active composer from outside it. */
  addComposerAttachment: (attachment: ComposerAttachment) => void;
  /** Drain the queued composer attachments (called by the composer). */
  clearPendingComposerAttachments: () => void;
  /** Stamp {@link ChatState.runnerLaunchedAt} now — call right after a
   *  successful `launchRunner`, for `sessionId` or the open session when omitted. */
  markRunnerLaunched: (sessionId?: string) => void;
  /**
   * Compact the active session's context. Posts a ``compact`` event to the
   * server, which summarises the conversation history in-place. No-ops when
   * there is no active conversation.
   */
  compact: () => Promise<void>;
  /** Run the harness's /clear; the view follows the session that continues the work. */
  clearContext: () => Promise<void>;
  /**
   * Rewind the active session to just before the prompt `itemId`: the server
   * forks the earlier history onto the same machine, and this opens the fork
   * with the prompt back in its composer.
   */
  rewindToPrompt: (itemId: string) => Promise<void>;
  /**
   * Refetch runner-backed session state for the active conversation.
   *
   * Used when a native runner comes online after being unreachable: the
   * runner-owned fields (Codex model catalog, terminal/session
   * metadata) may have changed while the browser only had a stale cached
   * snapshot. No-ops for inactive or missing conversations.
   */
  refreshSessionState: (conversationId?: string) => Promise<void>;
  /** Dismiss the too-many-tabs banner for the current over-budget episode. */
  dismissStreamBudgetBanner: () => void;
  /** Hide the launch's `action_required` banner while the launch keeps asking for *details*. */
  dismissSandboxAction: (details: string) => void;
  /**
   * Dismiss the /btw sidechat overlay.
   * TODO: reconcile with terminal Escape on native sessions.
   */
  dismissBtwSidechat: () => void;
}

/**
 * The root store's shape: the active conversation's state, flattened
 * alongside app-global state and the actions.
 *
 * The `ConversationState` half is a projection of whichever conversation is
 * active. Reading it is how components stay agnostic about that; writing it
 * is how the single active conversation is driven today.
 */
export interface ChatState extends ConversationState, AppChatState, ChatActions {}

let queryClient: QueryClient | null = null;
let unsubscribeSettingsMutations: (() => void) | undefined;

function sideChatSettingsPending(conversationId: string): boolean {
  return (
    (queryClient?.isMutating({ mutationKey: sideChatSettingsMutationKey(conversationId) }) ?? 0) > 0
  );
}

// Any semantic stream event makes a snapshot already in flight potentially
// stale. Heartbeats are filtered before this revision is bumped.
const streamEventRevisions = new Map<string, number>();
// Live turn edges only: a reopened stream's connect replay carries none.
const streamTurnEdgeRevisions = new Map<string, number>();
conversationRegistry.subscribeDisposed((id) => {
  streamEventRevisions.delete(id);
  streamTurnEdgeRevisions.delete(id);
  // A stop for a conversation no longer on hand could only reach a turn it can't see.
  cancelPendingInterrupt(id);
});

// Reconnects share a binding; only one usage request may hydrate it at a time.
const sessionUsageHydrations = new WeakSet<AbortController>();
// An entry's latest first usage read: only it clears `sessionUsageLoading`. Once a read
// settles, later background reads keep the known answer on screen.
const firstSessionUsageHydration = new WeakMap<ConversationEntry, AbortController>();
const settledSessionUsage = new WeakSet<ConversationEntry>();
const sessionUsageRevisions = new WeakMap<ConversationEntry, { cost: number; models: number }>();

// Snapshot reconciliation must teach the already-running stream pump which
// native preview messages have finalized, including warm session revisits.
const nativePreviewTombstonesByController = new WeakMap<AbortController, Set<string>>();

/**
 * Evict a conversation from the live registry.
 *
 * Called when a conversation is deleted: its entry must stop pumping and let go
 * of its stream.
 */
export function releaseConversation(id: string): void {
  conversationRegistry.release(id);
}

// Catalogs that resolved while their bind snapshot was still hydrating.
const racedNativeModelOptions = new Map<string, NativeModelOption[]>();
let pendingSeq = 0;
let queueSeq = 0;
/** Thrown inside `send` when the queue became held while the send waited for its turn. */
class QueueHeldError extends Error {}
/** Thrown inside `send` when an automatic resend's rate-limit time budget ran out first. */
class RateLimitBudgetSpentError extends Error {}

/**
 * Each session's Interrupt still waiting for the server to take it, with the turn it stops.
 * `adoptsTurn`: pressed on a turn whose id hadn't arrived yet, so it takes the next one reported.
 * `parked`: the turn was on `waiting` since, so a `running` that doesn't name it may be a later one.
 * `stream`: the stream it was pressed on, the only one that can confirm its turn.
 */
const pendingInterrupts = new Map<
  string,
  {
    request: AbortController;
    responseId: string | null;
    adoptsTurn: boolean;
    parked: boolean;
    stream: AbortController | null;
  }
>();

const UNCONFIRMED_STOP_NOTICE =
  "Couldn't confirm the stop reached the agent. If it's still working, press Interrupt again.";

/** Whether a status ends the turn; a turn parked on `waiting` can still resume. */
function endsTurn(status: SessionStatus): boolean {
  return status === "idle" || status === "failed";
}

/** Drop a session's waiting Interrupt, including a rate-limit resend not yet sent. */
function cancelPendingInterrupt(conversationId: string): void {
  const pending = pendingInterrupts.get(conversationId);
  if (pending === undefined) return;
  pendingInterrupts.delete(conversationId);
  pending.request.abort();
}

/** Drop every waiting Interrupt between tests. */
export function resetPendingInterruptsForTests(): void {
  for (const id of [...pendingInterrupts.keys()]) cancelPendingInterrupt(id);
}

/** A stop sent before its turn's id was known takes the first id its live stream reports. */
function adoptPendingStopTurn(conversationId: string, responseId: string | null | undefined): void {
  const pending = pendingInterrupts.get(conversationId);
  if (pending !== undefined && pending.responseId === null && pending.adoptsTurn && responseId) {
    pending.responseId = responseId;
  }
}

/**
 * Whether a snapshot can't tie a waiting stop to the turn it shows running: the stop's turn
 * is unknown, or the snapshot names none.
 */
function pendingStopTurnUnknown(
  conversationId: string,
  runningResponseId: string | null | undefined,
): boolean {
  const pending = pendingInterrupts.get(conversationId);
  return pending !== undefined && (pending.responseId === null || !runningResponseId);
}

/**
 * Drop a waiting stop whose turn can't be confirmed any more: it may never have landed.
 * Given `stream`, only a stop pressed on that stream.
 */
function dropUnconfirmedStop(conversationId: string, set: Setter, stream?: AbortController): void {
  const pending = pendingInterrupts.get(conversationId);
  // `stream` is the binding's controller, which a planned stream handoff keeps, so a stop stays
  // confirmable across one. If a replacement ever gets its own controller, move this guard.
  if (pending === undefined || (stream !== undefined && pending.stream !== stream)) return;
  cancelPendingInterrupt(conversationId);
  set({ stopRequested: false });
  toast.info(UNCONFIRMED_STOP_NOTICE);
}

/**
 * Whether a turn now running is a later one than the turn a waiting stop was for. A stop
 * pressed after its turn ended (only background work left) is for no turn, so any is later.
 */
function supersedesPendingStop(conversationId: string, responseId: string | null | undefined) {
  const pending = pendingInterrupts.get(conversationId);
  if (pending === undefined || !responseId) return false;
  return pending.responseId === null ? !pending.adoptsTurn : responseId !== pending.responseId;
}

/**
 * Whether an automatic resend of a refused message is past its time budget: a wait
 * stretched by a sleeping laptop or a long turn ahead of it. A manual Retry (a fresh
 * budget) and a message only held behind another (never refused) aren't.
 */
function rateLimitBudgetSpent(prior: RateLimitedRetries | undefined, now = Date.now()): boolean {
  return (
    prior?.since !== undefined && prior.retries > 0 && now - prior.since >= RATE_LIMITED_WAIT_MAX_MS
  );
}

/** A 429 naming no wait, standing in for a refusal whose budget ran out while it waited. */
function spentRateLimit(): ApiError {
  return new ApiError("Rate limit retry budget spent", 429, null);
}
// Orders the messages a rate limit refused, by first refusal.
let rateLimitOrderSeq = 0;
// When a send last latched local `status` to "streaming". Stamped on the way in
// and never cleared on the way out: after a normal turn `status` settles to
// "idle" on its own, so a leftover value is inert — only a `status` still
// reading "streaming" long afterwards makes it meaningful. The timestamp lives
// on each conversation's entry (`ConversationState.sendLatchedAt`), not here,
// so two hung sends can't share one scalar — see that field's note.

// A chain link must never be able to deadlock its successors. `postEvent`
// issues its fetch with no timeout, so a connection that dies mid-flight never
// settles and the send's `finally` never releases its link. Waiting on the
// prior send is therefore bounded: past this the successor proceeds anyway and
// only ordering degrades, which beats a composer that queues forever with no
// error and no recovery short of a page reload. Set well above any legitimate
// POST — a message can block on runner session-init or a sandbox-host wake,
// which take minutes — so this only ever fires on a send that is truly stuck,
// never reordering a slow one.
const SEND_CHAIN_MAX_WAIT_MS = 180_000;

function modelSelectionPending(state: ConversationState): boolean {
  // Claude reports its model before a prompt; other native CLIs may need a turn.
  return (
    state.pendingModelChange !== null ||
    (state.sessionModelSeeded && state.sessionHarness === "claude-native")
  );
}

// A native CLI can't take input until its sandbox is up, and a launch can take
// minutes; the server holds a message for less than that.
function nativeSandboxLaunching(state: ConversationState): boolean {
  return (
    state.isNativeTerminalSession &&
    state.sandboxStatus !== null &&
    state.sandboxStatus.stage !== "failed"
  );
}

// Restores a draft held through a launch whose end never reaches this tab; well
// past the time any launch is allowed to take.
const SANDBOX_LAUNCH_MAX_WAIT_MS = 20 * 60_000;

/** Whether a message sent now is held locally for startup rather than posted. */
export function wouldHoldSend(state: ConversationState): boolean {
  // The server saves startup messages itself, so it needs no local hold.
  return (
    !state.startupPending &&
    (modelSelectionPending(state) ||
      nativeSandboxLaunching(state) ||
      (state.sessionModelSeeded && state.sessionHarness === null))
  );
}

/**
 * Keep the draft local while native model startup or a model switch is pending,
 * or while a native session's sandbox launches.
 */
function waitForInitialDispatch(conversationId: string, tempId: string): Promise<boolean> {
  return new Promise((resolve, reject) => {
    // One deadline at a time: the launch's while the sandbox starts, then the model's.
    let timer: ReturnType<typeof setTimeout> | undefined;
    let deadline: "launch" | "model" | undefined;
    // Counts armed deadlines, so a model re-read can tell whether a newer one replaced it.
    let armedDeadlines = 0;
    let settled = false;
    const finish = (ready: boolean, error?: Error) => {
      if (settled) return;
      settled = true;
      clearTimeout(timer);
      unsubscribe();
      unsubscribeDisposed();
      if (error) reject(error);
      else resolve(ready);
    };
    const expireAfter = (phase: "launch" | "model", ms: number, message: string) => {
      if (deadline === phase) return;
      clearTimeout(timer);
      deadline = phase;
      const armed = ++armedDeadlines;
      timer = setTimeout(() => {
        if (phase === "launch") {
          finish(false, new Error(message));
          return;
        }
        // The stream does not replay `session.model`, so a report this tab missed
        // (a dropped stream, a sleeping laptop) would fail a ready runner's message.
        // `catch` first: a failed read must still reach the final check below.
        void adoptSnapshotModel(conversationId)
          .catch(() => undefined)
          .then(() => {
            check();
            // A launch during the read re-armed the deadlines; the newer one applies.
            if (armedDeadlines === armed) finish(false, new Error(message));
          });
      }, ms);
    };
    const check = () => {
      if (settled) return;
      const entry = conversationRegistry.peek(conversationId);
      const state = entry?.getState();
      if (
        !state ||
        entry?.disposed ||
        !state.pendingUserMessages.some((p) => p.tempId === tempId && p.initialDraft)
      ) {
        finish(false);
      } else if (state.conversationLoadError || state.sessionStatus === "failed") {
        finish(
          false,
          state.conversationLoadError ?? new Error("Session failed before the message was sent."),
        );
      } else if (state.isNativeTerminalSession && state.sandboxStatus?.stage === "failed") {
        const reason = state.sandboxStatus.error;
        finish(
          false,
          new Error(
            `The session's managed sandbox failed to launch${reason ? `: ${reason}` : "."}`,
          ),
        );
      } else if (!modelSelectionPending(state) && !nativeSandboxLaunching(state)) {
        finish(true);
      } else if (nativeSandboxLaunching(state)) {
        // The model can only start once the sandbox is up.
        expireAfter(
          "launch",
          SANDBOX_LAUNCH_MAX_WAIT_MS,
          "The sandbox did not finish launching. Please retry the message.",
        );
      } else {
        expireAfter(
          "model",
          SEND_CHAIN_MAX_WAIT_MS,
          "The model did not finish starting. Please retry the message.",
        );
      }
    };
    const unsubscribe = conversationRegistry.subscribe((id) => {
      if (id === conversationId) check();
    });
    const unsubscribeDisposed = conversationRegistry.subscribeDisposed((id) => {
      if (id === conversationId) finish(false);
    });
    check();
  });
}

/** Shared empty list, so edges that carry no agents don't re-render readers. */
const EMPTY_BACKGROUND_AGENTS: BackgroundTaskInfo[] = [];

/** The background agents a snapshot names; only a `waiting` snapshot carries them. */
function snapshotBackgroundAgents(session: Session): BackgroundTaskInfo[] {
  return session.status === "waiting"
    ? (session.backgroundAgents ?? EMPTY_BACKGROUND_AGENTS)
    : EMPTY_BACKGROUND_AGENTS;
}

/** Settle a seeded model from a snapshot, under the condition `sessionBindingPatch` uses at bind. */
function snapshotModelPatch(
  session: Session,
  s: Pick<ConversationState, "sessionModelSeeded">,
): Partial<ConversationState> {
  return s.sessionModelSeeded && session.llmModel != null
    ? { llmModel: session.llmModel, sessionModelSeeded: false }
    : {};
}

/** Adopt the model a fresh session snapshot shows, in case this tab's stream missed it. */
async function adoptSnapshotModel(conversationId: string): Promise<void> {
  const entry = conversationRegistry.peek(conversationId);
  if (entry === undefined) return;
  let session: Session;
  try {
    session = await withReadTimeout((signal) => getSessionSlim(conversationId, { signal }));
  } catch {
    return;
  }
  // A conversation reopened under the same id during the read is a different entry.
  if (entry.disposed) return;
  entrySetter(entry)((s) => snapshotModelPatch(session, s));
}

/**
 * Read one conversation's server-side status from the sidebar cache.
 *
 * The `["conversations"]` cache is kept live by the WS `/v1/sessions/updates`
 * overlay and the poll, so it is the one view of a session's real status that
 * does not depend on this tab's own send lifecycle.
 *
 * @returns the row's status, or `undefined` when no loaded page holds the row.
 */
function cachedConversationStatus(conversationId: string): string | undefined {
  if (queryClient === null) return undefined;
  for (const [, data] of queryClient.getQueriesData<ConversationsInfiniteData>({
    queryKey: ["conversations"],
  })) {
    for (const page of data?.pages ?? []) {
      for (const row of page.data) {
        if (row.id === conversationId) return row.status;
      }
    }
  }
  return undefined;
}

/**
 * Whether local `status: "streaming"` is a stranded latch rather than a live send.
 *
 * `postEvent` issues its fetch with no timeout, so a POST whose connection dies
 * mid-flight never settles: `send`'s `finally` never runs and `status` stays
 * "streaming" forever. That flag gates both the composer and the queue, so every
 * later message queues with no error and no recovery short of a page reload. A
 * turn whose terminal SSE edge was lost strands it the same way.
 *
 * Nothing separates a stuck send from a slow one except elapsed time, so the
 * latch is overridden only once it has outlived any plausible POST AND the
 * session's own row disagrees with it. A live streaming response is never stale.
 */
function sendLatchIsStranded(s: ChatState): boolean {
  if (s.sendLatchedAt === null || Date.now() - s.sendLatchedAt < SEND_CHAIN_MAX_WAIT_MS)
    return false;
  if (s.activeResponse?.state === "streaming") return false;
  return s.conversationId !== null && cachedConversationStatus(s.conversationId) === "idle";
}

// One send chain per conversation, keyed by conversation id. A `send` waits on
// the previous send TO THE SAME CONVERSATION before issuing its POST, so
// rapid-fire messages reach the server in submission order (concurrent `fetch`
// POSTs have no ordering guarantee). Per conversation, not global: ordering is
// only meaningful within a session, and a shared chain lets a stalled send to
// one conversation delay an unrelated one. Chains only ever resolve, never
// reject.
//
// The chain is a mutable box rather than a bare promise so a new chat's chain
// can be RE-KEYED as one unit. Its `tail` is whatever the most recent entrant
// is waiting to release, so migrating the box carries every already-queued
// follower with it; replacing a bare promise under the new key would strand
// them behind the wrong link. See `enterSendChain`.
interface SendChain {
  tail: Promise<void>;
}
const sendChains = new Map<string | symbol, SendChain>();

/**
 * Sends whose POST has not settled, by stable id, flagged `true` once a live
 * `session_input_consumed` named the id. Read by `send()`'s failure path: that
 * acknowledgement proves THIS attempt was taken even when the POST's answer is
 * lost and an earlier refused attempt's item already sits in the transcript.
 */
const inFlightSends = new Map<string, boolean>();

// Sends with no conversation id yet (brand-new chat) serialize together: the
// session is created inside the chained work, so they can't key by id. A
// non-string key can never collide with a conversation id.
const NEW_SESSION_SEND_CHAIN_KEY = Symbol("new-session");

// Re-export for callers that already import it from the store.
export { isTempConvId } from "@/lib/tempConversationId";

/**
 * A temp URL with no live registry entry — a reload or fresh tab landed on a
 * `temp:` id whose client-only conversation no longer exists (it can't be
 * re-created). ChatPage redirects these to landing so the URL-keyed landing
 * selection isn't stuck on a permanently read-only phantom chat.
 */
export function isStaleTempConvId(id: string | null | undefined): boolean {
  return isTempConvId(id) && conversationRegistry.peek(id as string) === undefined;
}

/**
 * Take a slot in a conversation's send chain.
 *
 * :param conversationId: Conversation to serialize against, or ``null`` for a
 *     send whose session doesn't exist yet (a brand-new chat). Null callers
 *     share one chain, which is what orders the create-then-post race.
 * :returns: ``waitForPrior`` (a bounded wait on the prior send), ``rekey`` to
 *     call once a new chat's real session id is known, and ``releaseSend`` to
 *     call after the work settles (in a ``finally``).
 */
function enterSendChain(conversationId: string | null): {
  waitForPrior: () => Promise<void>;
  rekey: (resolvedConversationId: string) => void;
  releaseSend: () => void;
} {
  const key: string | symbol = conversationId ?? NEW_SESSION_SEND_CHAIN_KEY;
  let chain = sendChains.get(key);
  if (chain === undefined) {
    chain = { tail: Promise.resolve() };
    sendChains.set(key, chain);
  }
  const priorSend = chain.tail;
  let releaseSend: () => void = () => {};
  const slot = new Promise<void>((resolve) => {
    releaseSend = resolve;
  });
  // Everything entering after us waits on our slot, so the chain stays a strict
  // FIFO of submission order.
  chain.tail = slot;
  // Captured, not re-read: `rekey` may move this chain to another key, and our
  // release must still find the box we actually queued on.
  const ownChain = chain;
  return {
    waitForPrior: async () => {
      // Bounded so a stalled send can't deadlock its successors: `postEvent`
      // has no timeout, so a POST whose connection dies never settles and its
      // link never releases. Past SEND_CHAIN_MAX_WAIT_MS the successor proceeds
      // anyway — only ordering degrades, versus a composer that queues forever.
      let timer: ReturnType<typeof setTimeout> | undefined;
      try {
        await Promise.race([
          priorSend,
          new Promise<void>((resolve) => {
            timer = setTimeout(resolve, SEND_CHAIN_MAX_WAIT_MS);
          }),
        ]);
      } finally {
        if (timer !== undefined) clearTimeout(timer);
      }
    },
    rekey: (resolvedConversationId) => {
      // A brand-new chat's id exists only after `createSession`, so this chain
      // starts under the new-session key. `ensureBoundSession` then publishes
      // that id to the store and awaits its bind — a send issued in that window
      // resolves the real id, and would find an empty chain and overtake us.
      //
      // So this MUST run while the id is still private to the creating call:
      // `ensureBoundSession` invokes it via `onSessionResolved`, immediately
      // after `createSession` and before anything publishes the id.
      //
      // The WHOLE chain moves, not just this send's slot: followers that queued
      // under the new-session key are already waiting on `ownChain.tail`, so
      // re-pointing the box preserves their order behind us. Installing a bare
      // slot at the new key instead would let a send arriving after the id is
      // published wait on US rather than on the true tail, and the two would
      // then POST concurrently and could arrive out of order.
      if (sendChains.get(resolvedConversationId) === ownChain) return;
      // A pre-existing chain under the real id can't happen (the id was just
      // minted), but if it somehow did, splice ours behind it rather than
      // dropping its queued sends on the floor.
      const existing = sendChains.get(resolvedConversationId);
      if (existing !== undefined && existing !== ownChain) {
        const priorTail = existing.tail;
        ownChain.tail = priorTail.then(() => ownChain.tail);
      }
      if (sendChains.get(NEW_SESSION_SEND_CHAIN_KEY) === ownChain) {
        sendChains.delete(NEW_SESSION_SEND_CHAIN_KEY);
      }
      sendChains.set(resolvedConversationId, ownChain);
    },
    releaseSend: () => {
      // Drop the chain when nothing is queued behind us — our slot is still its
      // tail — so the map can't grow without bound across a long session's
      // conversations. A follower would have replaced `tail`, and must keep it.
      if (ownChain.tail === slot) {
        for (const [k, v] of sendChains) {
          if (v === ownChain) sendChains.delete(k);
        }
      }
      releaseSend();
    },
  };
}
let flashTimer: ReturnType<typeof setTimeout> | null = null;
const workspaceInvalidationTimers = new Map<string, ReturnType<typeof setTimeout>>();

// Background-flush throttle, kept OUT of store state so it can't re-trigger the
// queue effect. A conversation currently mid-POST (inFlight) or in its
// post-failure cooldown is skipped, so `flushBackgroundQueues` can't spin into
// a tight retry loop against a persistently-failing idle conversation — a
// failed POST leaves it idle in the cache, which would otherwise re-fire on
// every re-queue. Cooldown paces retries to roughly the sidebar poll cadence.
const BACKGROUND_FLUSH_COOLDOWN_MS = 5_000;
const backgroundFlushInFlight = new Set<string>();
const backgroundFlushCooldownUntil = new Map<string, number>();
// Background host-hold state; the timer runs the recheck when no flush would.
const backgroundHostSeenOffline = new Set<string>();
const backgroundHostRecheckAt = new Map<string, number>();
const backgroundHostRecheckTimers = new Map<
  string,
  { at: number; timer: ReturnType<typeof setTimeout> }
>();
// One resend timer per conversation with a send held for its starting sandbox.
const sandboxHoldRetryTimers = new Map<string, ReturnType<typeof setTimeout>>();
// `failed` stages a later `sandbox_starting` refusal outdated: a snapshot never replaces a
// `failed` stage, so without this an old launch's failure would end a new launch's hold.
const outdatedSandboxFailures = new WeakSet<SandboxStatus>();

// Remembers each File's successful upload so a retry reuses the server-assigned
// file_id instead of re-uploading the blob (which would orphan the prior one).
// Retries re-send the same File objects — background flush re-queues them on a
// cooldown, and any send whose post fails after an upload succeeded — so keying
// by File identity dedupes across attempts. Keyed by session too, since a File
// could be sent to more than one. WeakMap so entries vanish when the File is
// dropped from the queue/pending state.
type UploadedFileBlock = Extract<ContentBlock, { file_id: string }>;
/** A resource one send attempt created, held privately until its POST starts. */
interface OwnedUpload {
  file: File;
  block: UploadedFileBlock;
}

/** Publishes uploads to the shared cache, so a later send with the same File reuses them. */
function publishUploads(sessionId: string, uploads: readonly OwnedUpload[]): void {
  for (const { file, block } of uploads) {
    const bySession = uploadedFileBlockCache.get(file) ?? new Map<string, UploadedFileBlock>();
    bySession.set(sessionId, block);
    uploadedFileBlockCache.set(file, bySession);
  }
}
const uploadedFileBlockCache = new WeakMap<File, Map<string, UploadedFileBlock>>();
/** The error a stopped upload's send reports; a parked one shows it in place of a server reason. */
const UPLOAD_CANCELLED_MESSAGE = "Upload cancelled";

/** The placeholder id an attachment carries until its upload returns the real one. */
function pendingFileIdOf(file: File): string {
  return `${PENDING_FILE_PREFIX}${attachmentKey(file)}`;
}

const RATE_LIMITED_BUBBLE_PREFIX = "rate-limited:";

/** The transcript bubble of a rate-limited send, the same while it waits and while it goes again. */
export function rateLimitedBubbleId(stableId: string): string {
  return `${RATE_LIMITED_BUBBLE_PREFIX}${stableId}`;
}

/** Whether a pending bubble is a rate-limited send, already on screen before it went again. */
export function isRateLimitedBubbleId(itemId: string): boolean {
  return itemId.startsWith(RATE_LIMITED_BUBBLE_PREFIX);
}

/** A message's content before the server has it: its text, and placeholder attachment chips. */
export function pendingMessageContent(text: string, files?: File[]): MessageContentBlock[] {
  const pendingFileBlocks: MessageContentBlock[] = (files ?? []).map((file) => {
    const filename = file.name || "image.png";
    // Key the placeholder id on the File's stable identity, not its name:
    // pasted screenshots all arrive named "image.png", so a name-derived
    // id would collide across attachments and strand a ghost chip (React
    // dedupes on the shared key) until a refresh replaces it with the
    // server's unique file_id.
    const fileId = pendingFileIdOf(file);
    return file.type.startsWith("image/")
      ? { type: "input_image" as const, file_id: fileId, filename }
      : { type: "input_file" as const, file_id: fileId, filename };
  });
  return [...pendingFileBlocks, ...(text.trim() ? [{ type: "input_text" as const, text }] : [])];
}

/** How a batch upload is observed and stopped: see `uploadFileBlocks`. */
export interface UploadBatchGuard {
  signal?: AbortSignal;
  /** Told when each file's upload begins, so a failure can name the file. */
  onFileStart?: (file: File) => void;
  onProgress?: (file: File, loaded: number, total: number | null) => void;
  /** Told of each resource this batch created; a reused cache hit is not reported. */
  onUploaded?: (file: File, block: UploadedFileBlock) => void;
  /** Uploads already created for these Files, reused before the shared cache is consulted. */
  reuse?: Map<File, UploadedFileBlock>;
  /** Keep the batch's uploads out of the shared cache; the caller publishes them once posted. */
  deferPublish?: boolean;
  /** Off where the caller resends a rate-limited batch itself. */
  retryRateLimited?: boolean;
}

/** Keep new uploads private to their batch until every file succeeds. */
async function uploadFileBlock(
  sessionId: string,
  file: File,
  newUploads: Map<File, UploadedFileBlock>,
  guard: UploadBatchGuard,
): Promise<UploadedFileBlock> {
  const cached =
    newUploads.get(file) ??
    guard.reuse?.get(file) ??
    uploadedFileBlockCache.get(file)?.get(sessionId);
  if (cached !== undefined) return cached;
  guard.onFileStart?.(file);
  const { onProgress } = guard;
  const uploaded = await uploadFile(sessionId, file, {
    signal: guard.signal,
    onUploadProgress: onProgress && ((loaded, total) => onProgress(file, loaded, total)),
    retryRateLimited: guard.retryRateLimited,
  });
  const block: UploadedFileBlock = file.type.startsWith("image/")
    ? { type: "input_image", file_id: uploaded.id, filename: uploaded.filename }
    : { type: "input_file", file_id: uploaded.id, filename: uploaded.filename };
  newUploads.set(file, block);
  guard.onUploaded?.(file, block);
  return block;
}

/** Build a file from a base64 `data:` URI, e.g. an image or document a prompt carried inline. */
function fileFromDataUri(dataUri: string, filename: string): File {
  const match = dataUri.match(/^data:([^;,]+)(?:;[^;,]+=[^;,]*)*;base64,(.*)$/s);
  if (!match) throw new Error("Not a base64 data URI");
  const binary = atob(match[2]!);
  const bytes = Uint8Array.from(binary, (char) => char.charCodeAt(0));
  return new File([bytes], filename, { type: match[1] });
}

/** Downloads rewind attachments, reuses copied file IDs, and warns about failed downloads. */
async function rewindAttachmentFiles(
  sessionId: string,
  attachments: readonly RewindAttachment[],
): Promise<File[]> {
  const downloads = await Promise.all(
    attachments.map(async (attachment) => {
      try {
        // An inline attachment has no stored copy; it uploads on send like a new one.
        const inline = attachment.imageUrl ?? attachment.fileData;
        if (inline) return fileFromDataUri(inline, attachment.filename);
        if (!attachment.fileId) return null;
        const file = await downloadSessionFile(sessionId, attachment.fileId, attachment.filename);
        const block: UploadedFileBlock = {
          type: attachment.type,
          file_id: attachment.fileId,
          filename: attachment.filename,
        };
        uploadedFileBlockCache.set(file, new Map([[sessionId, block]]));
        return file;
      } catch (err) {
        console.warn("Couldn't restore a rewound prompt's attachment", err);
        return null;
      }
    }),
  );
  const missing = attachments.filter((_attachment, index) => downloads[index] === null);
  if (missing.length > 0) {
    const names = missing.map((attachment) => attachment.filename).join(", ");
    toast.warning(`Couldn't restore ${names} to the composer. Attach again to send.`);
  }
  return downloads.filter((file): file is File => file !== null);
}

/**
 * Upload `files` to a session in order, as the content blocks a user message carries.
 * A failure removes the batch's earlier uploads and rejects with the first failure's error.
 */
export async function uploadFileBlocks(
  sessionId: string,
  files: readonly File[],
  guard: UploadBatchGuard = {},
): Promise<ContentBlock[]> {
  const blocks: ContentBlock[] = [];
  const newUploads = new Map<File, UploadedFileBlock>();
  try {
    // Stop at the first failure so later uploads cannot outlive a requeued send.
    for (const file of files) {
      // oxlint-disable-next-line no-await-in-loop
      blocks.push(await uploadFileBlock(sessionId, file, newUploads, guard));
    }
  } catch (error) {
    await Promise.all(
      [...newUploads.values()].map(async (block) => {
        try {
          await deleteSessionFile(sessionId, block.file_id);
        } catch (cleanupError) {
          console.warn("Couldn't remove an upload from a failed attachment batch", cleanupError);
        }
      }),
    );
    throw error;
  }
  if (!guard.deferPublish) {
    publishUploads(
      sessionId,
      [...newUploads].map(([file, block]) => ({ file, block })),
    );
  }
  return blocks;
}

// Must match the message-highlight animation duration in index.css.
const FLASH_DURATION_MS = 1500;
const WORKSPACE_INVALIDATION_DEBOUNCE_MS = 750;

export const ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS = 60_000;
// A session snapshot or items read still unanswered after this counts as failed,
// so its caller retries instead of waiting on a request the server never answers.
export const SESSION_READ_TIMEOUT_MS = 15_000;
export const ACTIVE_SESSION_STATUS_RECONCILE_TIMEOUT_MS = SESSION_READ_TIMEOUT_MS;
// A send whose POST is still open after this says so on its bubble.
export const SEND_STILL_SENDING_AFTER_MS = 10_000;
// After the stream reconnects, `reconcileActiveSessionStatus` runs once
// immediately — but a server that just restarted may not have reprocessed the
// in-flight turn's completion yet, so that read can see a stale "running" and
// leave the tab on "Working…" until the 60s periodic reconcile. These short
// catch-up delays re-read status a few times over the first ~20s so a status
// that settles right after reconnect is reflected in seconds, not up to a
// minute. Each call is guarded + idempotent (see reconcileActiveSessionStatus).
export const RECONNECT_STATUS_CATCHUP_DELAYS_MS = [3_000, 8_000, 20_000] as const;
// A reverse proxy serves 404 for the stream route for the ~10-60s a backend
// container takes to restart (upgrade, config change, re-seed bounce), so a
// 404 mid-restart must not be treated as permanent. Bound the retries instead
// of trusting them forever, so a truly deleted/invalid conversation still
// gives up rather than polling it forever.
const MAX_TRANSIENT_404_RETRIES = 10;
// A login page means the sign-in expired, which no retry renews. A maintenance
// page during a restart looks the same, so give up only after one outlasts a restart.
const NON_SSE_STREAM_GIVE_UP_MS = 60_000;
// One failed open can be a blip; a second in a row is worth asking the auth edge
// whether the sign-in is what failed.
const SIGN_IN_PROBE_AFTER_FAILED_OPENS = 2;

/**
 * Make `id` the live, active conversation and return setters bound to its entry.
 *
 * Test-only seam. Production reaches this state through `switchTo` /
 * `ensureBoundSession`, which also bind a stream and fetch a snapshot; tests
 * usually want the state without the network. Seeding through the root store
 * instead would write to the projection, which the next mirror overwrites.
 *
 * :param id: conversation to bind, or ``null`` for the landing route.
 * :param state: optional initial conversation state.
 * :returns: the entry's `(set, get)` pair, for driving `startStreamPump` and
 *     friends the way production does.
 */
export function bindConversationForTest(
  id: string | null,
  state?: Partial<ConversationState>,
): { set: Setter; get: Getter } {
  useChatStore.setState({ conversationId: id });
  conversationRegistry.setActive(id);
  if (id === null) {
    useChatStore.setState(createInitialConversationState() as Partial<ChatState>);
    return { set: setActive, get: () => useChatStore.getState() };
  }
  const entry = conversationRegistry.acquire(id);
  if (state !== undefined) entry.setState(state);
  mirrorActiveEntry();
  return { set: entrySetter(entry), get: entryGetter(entry) };
}

/**
 * Initialize the store with the app's QueryClient. Called once at app
 * boot from `main.tsx`. Without this the store can't fetch items
 * through the cache or invalidate the conversations query when a new
 * conversation is created.
 */
export function initChatStore(client: QueryClient): void {
  unsubscribeSettingsMutations?.();
  for (const timer of workspaceInvalidationTimers.values()) {
    clearTimeout(timer);
  }
  workspaceInvalidationTimers.clear();
  backgroundFlushInFlight.clear();
  backgroundFlushCooldownUntil.clear();
  backgroundHostSeenOffline.clear();
  backgroundHostRecheckAt.clear();
  for (const { timer } of backgroundHostRecheckTimers.values()) clearTimeout(timer);
  backgroundHostRecheckTimers.clear();
  for (const timer of sandboxHoldRetryTimers.values()) clearTimeout(timer);
  sandboxHoldRetryTimers.clear();
  // Drop every live conversation: their streams must not outlive the app (or,
  // in tests, leak into the next case).
  conversationRegistry.clear();
  // Drop this tab's held stream slots; disposed pumps release their own locks,
  // and a boot/reset starts from an empty set.
  heldStreamSlots.clear();
  streamSlotOwners.clear();
  // Reset the POST-ordering chains so a prior run's unresolved send can't block
  // the next one (production calls this once at boot; tests call it per case).
  // The send latch is per-conversation state now, cleared with the registry above.
  sendChains.clear();
  startupReads.clear();
  queryClient = client;
  unsubscribeSettingsMutations = client.getMutationCache().subscribe((event) => {
    if (event.type !== "updated" || !["success", "error"].includes(event.action.type)) return;
    const [kind, conversationId] = event.mutation.options.mutationKey ?? [];
    if (kind !== SIDE_CHAT_SETTINGS_MUTATION || typeof conversationId !== "string") return;
    // A pane may be closed when the save settles; the store owns queue resumption.
    useChatStore.getState().maybeFlushQueuedHead(conversationId);
    useChatStore.getState().flushBackgroundQueues();
  });
}

function scheduleWorkspaceFilesystemInvalidation(sessionId: string): void {
  if (workspaceInvalidationTimers.has(sessionId)) return;
  const timer = setTimeout(() => {
    workspaceInvalidationTimers.delete(sessionId);
    queryClient?.invalidateQueries({
      queryKey: ["workspace-changed-files", sessionId],
    });
    queryClient?.invalidateQueries({
      queryKey: ["workspace-all-files", sessionId],
    });
    queryClient?.invalidateQueries({
      queryKey: ["workspace-dir", sessionId],
      refetchType: "none",
    });
    queryClient?.invalidateQueries({
      queryKey: ["workspace-dir-listing", sessionId],
      refetchType: "none",
    });
    // Environment availability (root/home → the Files tab gate) can
    // change too: the post-switch runner reset publishes this same event
    // after closing the old agent's cached OSEnv, so an os_env-boundary
    // agent switch must refetch availability or the tab stays stale for
    // the query's 60 s staleTime. Active in AppShell, so the default
    // refetch flips the tab promptly.
    queryClient?.invalidateQueries({
      queryKey: ["workspace-environment", sessionId],
    });
  }, WORKSPACE_INVALIDATION_DEBOUNCE_MS);
  workspaceInvalidationTimers.set(sessionId, timer);
}

/** Refetch the Files panel's queries now that a sandbox runner can serve them. */
function refetchWorkspaceAfterLaunch(sessionId: string): void {
  for (const prefix of [
    "workspace-environment",
    "workspace-changed-files",
    "workspace-all-files",
  ]) {
    const queryKey = [prefix, sessionId];
    // Invalidation alone would reuse a request (or retry) sent before the runner was bound.
    void queryClient?.cancelQueries({ queryKey });
    void queryClient?.invalidateQueries({ queryKey });
  }
}

/**
 * First message handed off from NewChatDialog to ChatPage.
 *
 * `skill` is set when the landing composer recognised the text as an
 * invocation of one of the chosen agent's bundled skills (e.g.
 * `"/review-pr 123"`): ChatPage's auto-send then posts a
 * `slash_command` event (so the server resolves the skill) instead of
 * a plain message that would reach the agent as literal `/name` text.
 * `null` means plain text — including native-terminal sessions, where
 * the vendor CLI interprets slash commands itself.
 */
export interface PendingInitialPrompt {
  /** Sanitized full text the user typed, e.g. `"/review-pr 123"`. */
  text: string;
  /** Matched bundled-skill invocation, or `null` for a plain message. */
  skill: { name: string; args: string } | null;
  /** Attachments picked on the landing composer; sent with the plain
   *  first message. Skill invocations don't carry files (same as the
   *  in-session composer's slash-command path). */
  files?: File[];
}

// First-message handoff from NewChatDialog to ChatPage, keyed by the
// new conversation id. Lives outside the zustand state on purpose: it's
// a one-shot transport, not reactive render state, and writing it must
// not trigger a re-render of any subscriber. Replaces the old
// router-`location.state` handoff, which doesn't survive the embed's
// host-provided routing (the host router may not carry react-router
// state through navigate() → useLocation()). Both surfaces share this
// module-level singleton, so it works identically standalone and embedded.
// Stashed prompts per conversation, oldest first; each is consumed once, in order.
const pendingInitialPrompts = new Map<string, PendingInitialPrompt[]>();
// Pages showing a conversation, each listening for prompts stashed for it.
const initialPromptListeners = new Map<string, Set<() => void>>();

/**
 * Stash the first message for a freshly created conversation so ChatPage
 * can auto-send it once the session is ready. Called by NewChatDialog
 * immediately before it navigates to `/c/:conversationId`.
 *
 * @param conversationId The new conversation's id, e.g. `"conv_abc123"`.
 * @param prompt The user's first message (already sanitized by the
 *   dialog) plus its matched skill invocation, if any. Prompts with no
 *   content — empty `text` AND no `files` — are ignored so a blank
 *   prompt never queues an auto-send. An image-only draft (blank text
 *   with attachments) is real content and queues normally: the send
 *   path omits the `input_text` block for blank text, so the first
 *   message arrives as `input_image` blocks alone.
 */
export function setPendingInitialPrompt(
  conversationId: string,
  prompt: PendingInitialPrompt,
): void {
  if (!prompt.text && !prompt.files?.length) return;
  pendingInitialPrompts.set(conversationId, [
    ...(pendingInitialPrompts.get(conversationId) ?? []),
    prompt,
  ]);
  for (const listener of initialPromptListeners.get(conversationId) ?? []) listener();
}

/**
 * Hear each prompt stashed for `conversationId` while the listener is subscribed, so a page
 * already showing the session takes a floating-panel launch that arrives after its route.
 *
 * @returns An unsubscribe function.
 */
export function onPendingInitialPrompt(conversationId: string, listener: () => void): () => void {
  const listeners = initialPromptListeners.get(conversationId) ?? new Set<() => void>();
  listeners.add(listener);
  initialPromptListeners.set(conversationId, listeners);
  return () => {
    listeners.delete(listener);
    if (listeners.size === 0 && initialPromptListeners.get(conversationId) === listeners) {
      initialPromptListeners.delete(conversationId);
    }
  };
}

/**
 * Read and remove the pending first message for a conversation. Read-once
 * (get + delete): the delete is what prevents a refresh/back from
 * replaying the prompt, replacing the old `navigate(..., { state: null })`
 * clear.
 *
 * @param conversationId The conversation id to consume for, e.g.
 *   `"conv_abc123"`.
 * @returns The stashed prompt, or `null` when none was set (or it was
 *   already consumed).
 */
export function consumePendingInitialPrompt(conversationId: string): PendingInitialPrompt | null {
  const [prompt, ...rest] = pendingInitialPrompts.get(conversationId) ?? [];
  if (prompt === undefined) return null;
  if (rest.length === 0) pendingInitialPrompts.delete(conversationId);
  else pendingInitialPrompts.set(conversationId, rest);
  return prompt;
}

/**
 * Put back a prompt a page consumed but didn't send, ahead of any stashed since. It doesn't notify
 * listeners, so the page putting it back doesn't take it again.
 */
export function returnPendingInitialPrompt(
  conversationId: string,
  prompt: PendingInitialPrompt,
): void {
  pendingInitialPrompts.set(conversationId, [
    prompt,
    ...(pendingInitialPrompts.get(conversationId) ?? []),
  ]);
}

/** A launch note's bubble, built from the note each time it renders; the store never holds it. */
export function launchNoteBubble(note: LaunchNote): PendingUserMessage {
  return initialDraftBubble(`note_${note.stableId}`, note.text, note.files);
}

const HARNESS_CATALOG_QUERY = {
  queryKey: ["harness-labels"] as const,
  queryFn: fetchHarnessCatalog,
  staleTime: 30_000,
};

/**
 * Resolve the SDK harness's declared family from the same catalog as the picker.
 * Use cached data immediately and refresh stale entries in the background.
 * Native harnesses keep their wrapper-label gate; no cache still awaits discovery.
 */
async function effortFamilyForSession(
  session: { harness?: string | null } | null | undefined,
): Promise<string | null> {
  if (queryClient === null || !session?.harness) return null;
  if (nativeCodingAgentForHarness(session.harness)) return null;
  let catalog: HarnessCatalog | undefined;
  try {
    catalog = await queryClient.ensureQueryData({
      ...HARNESS_CATALOG_QUERY,
      revalidateIfStale: true,
    });
  } catch {
    catalog = queryClient.getQueryData<HarnessCatalog>(HARNESS_CATALOG_QUERY.queryKey);
  }
  return catalog?.effortFamilies[session.harness] ?? null;
}

/**
 * Synchronous variant for the hydration path: the declared family from the
 * catalog already in cache, or ``undefined`` when no catalog has loaded yet.
 * Never awaits — the transcript must not wait on ``/v1/harnesses``. When the
 * catalog is absent it is prefetched in the background for the next lookup.
 */
function cachedEffortFamilyForSession(
  session: { harness?: string | null } | null | undefined,
): string | null | undefined {
  if (queryClient === null || !session?.harness) return null;
  if (nativeCodingAgentForHarness(session.harness)) return null;
  const catalog = queryClient.getQueryData<HarnessCatalog>(HARNESS_CATALOG_QUERY.queryKey);
  if (catalog === undefined) {
    void queryClient.prefetchQuery(HARNESS_CATALOG_QUERY);
    return undefined;
  }
  return catalog.effortFamilies[session.harness] ?? null;
}

export const useChatStore = create<ChatState>((_rootSet, get) => ({
  conversationId: null,
  redirectToConversationId: null,
  rewindPrefill: null,
  blocks: [],
  loadedItemIds: [],
  pendingUserMessages: [],
  failedUploads: [],
  settledShellInputs: [],
  settledCommandIds: [],
  btwSidechat: null,
  queuedMessages: [],
  activeResponse: null,
  interruptedResponseIds: [],
  status: "idle",
  sessionStatus: "idle",
  backgroundTaskCount: 0,
  backgroundTasks: [],
  backgroundAgents: [],
  blockedOn: null,
  streamShowsRunning: false,
  stopRequested: false,
  isNativeTerminalSession: false,
  nativeVendorOwnsModel: false,
  boundAgentId: null,
  boundAgentName: null,
  loadingConversation: false,
  conversationLoadError: null,
  sessionModelOverride: null,
  sessionReasoningEffort: null,
  sessionModelSeeded: false,
  sessionHostId: null,
  costControlModeOverride: null,
  subagentRoutingOverride: null,
  codexPlanMode: false,
  claudePermissionMode: "",
  codexApprovalMode: "",
  hasMoreHistory: false,
  loadingMoreHistory: false,
  oldestItemId: null,
  flashItemId: null,
  pendingComposerAttachments: [],
  streamBudgetExceeded: false,
  streamBudgetBannerDismissed: false,
  failedSendDraft: null,
  pendingRetryStableId: null,
  restoredSendDraft: null,
  sendLatchedAt: null,
  sendLatchSeenRunning: null,
  llmModel: null,
  pendingModelChange: null,
  sessionHarness: null,
  awaitingSideChatFor: null,
  sideChatToOpen: null,
  sideChatSelectionTarget: null,
  sideChatDrafts: {},
  sideChatComposers: {},
  subAgentName: null,
  contextWindow: null,
  tokensUsed: null,
  sessionCostUsd: null,
  sessionUsageByModel: null,
  sessionUsageLoading: false,
  gitBranch: null,
  todos: [],
  codexModelOptions: [],
  terminalPending: false,
  runnerLaunchedAt: null,
  viewers: [],
  sandboxStatus: null,
  sandboxActionDismissed: null,
  startupPending: false,
  failedInputs: [],
  mcpStartup: null,
  mcpStartupLaunch: { pending: false, dismissed: false },
  abortController: null,
  historyGeneration: 0,

  enqueueMessage: (text, files, replyDraft, targetId, opts) => {
    const target = queueTarget(get, targetId);
    if (target === null) return null;
    const { conversationId, boundAgentId, sessionHarness, startupPending } = target.state;
    if (conversationId === null) return null;
    const waitingForHost = opts?.waitingForHost === true;
    if (
      !waitingForHost &&
      startupPending &&
      boundAgentId &&
      !isCompactControl(sessionHarness, text, files)
    ) {
      void get().send(text, boundAgentId, files, {
        replyDraft,
        pinnedConversationId: conversationId,
      });
      return null;
    }
    queueSeq += 1;
    const queueId = `q_${queueSeq}`;
    const stableId = randomUUID().replace(/-/g, "");
    const offScreen = targetId !== undefined && targetId !== get().conversationId;
    target.write((s) => ({
      // Queueing consumes the composer like a send does: a restored failed
      // send is no longer what the composer holds, and the queued message
      // carries its own id, so neither the tracker nor the retry id may
      // outlive this submission.
      pendingRetryStableId: null,
      restoredSendDraft: null,
      queuedMessages: [
        ...s.queuedMessages,
        {
          queueId,
          text,
          ...(isCompactControl(sessionHarness, text, files) ? { command: "compact" as const } : {}),
          stableId,
          conversationId,
          ...(boundAgentId !== null ? { agentId: boundAgentId } : {}),
          ...(files && files.length > 0 ? { files } : {}),
          ...(replyDraft ? { replyDraft } : {}),
          ...(waitingForHost ? { waitingForHost } : {}),
          ...(offScreen ? { offScreen } : {}),
        },
      ],
    }));
    if (opts?.drainInStore) watchEntryQueue(conversationId);
    // A message queued while the agent is idle (a race where the send routed
    // to the queue but the turn had already ended) would otherwise wait for an
    // idle edge that never comes — flush now, unless it waits for the host.
    if (!waitingForHost) get().maybeFlushQueuedHead(targetId);
    return get().queuedMessages.some((m) => m.queueId === queueId) ? queueId : null;
  },

  dequeueMessage: (queueId) => {
    setActive((s) => ({
      queuedMessages: s.queuedMessages.filter((m) => m.queueId !== queueId),
    }));
  },

  releaseHostHeldMessages: (conversationId) => {
    setActive((s) => {
      if (!waitsForHost(s.queuedMessages, conversationId)) return {};
      return {
        queuedMessages: s.queuedMessages.map((m) =>
          m.conversationId === conversationId && m.waitingForHost
            ? { ...m, waitingForHost: false }
            : m,
        ),
      };
    });
  },

  reorderQueuedMessage: (queueId, beforeQueueId) => {
    setActive((s) => {
      const moved = s.queuedMessages.find((m) => m.queueId === queueId);
      if (moved === undefined || queueId === beforeQueueId) return {};
      const conversationId = moved.conversationId;

      // Reorder only within this conversation's messages, in their current
      // relative order, then drop `moved` before its target (or at the end).
      const own = s.queuedMessages.filter((m) => m.conversationId === conversationId);
      const without = own.filter((m) => m.queueId !== queueId);
      const at =
        beforeQueueId === null
          ? without.length
          : without.findIndex((m) => m.queueId === beforeQueueId);
      if (at === -1) return {}; // target isn't in this conversation — no-op
      const reordered = [...without.slice(0, at), moved, ...without.slice(at)];
      if (reordered.every((m, i) => m.queueId === own[i]?.queueId)) return {}; // unchanged

      // Refill this conversation's slots (their absolute positions in the flat
      // array) with the reordered run; other conversations' entries stay put.
      let next = 0;
      return {
        queuedMessages: s.queuedMessages.map((m) =>
          m.conversationId === conversationId ? reordered[next++]! : m,
        ),
      };
    });
  },

  steerMessage: (queueId) => {
    const s = get();
    const target = s.queuedMessages.find((m) => m.queueId === queueId);
    const agentId = target?.agentId ?? s.boundAgentId;
    if (target === undefined || agentId === null) return;
    if (sideChatSettingsPending(target.conversationId)) return;
    if (holdsQueue(s.queuedMessages, target.conversationId)) return;
    // Nor past a message a rate limit refused earlier (e.g. one waiting for its Retry).
    const others = s.queuedMessages.filter((m) => m.queueId !== queueId);
    if (rateLimitHoldsQueue(others, target.conversationId, target.rateLimit?.order)) return;
    if (target.command === "compact" && rejectBusyCompact(target.conversationId)) return;
    // Nothing can be steered past a first message still held for startup; it stays queued.
    const targetState = setterForState(target.conversationId);
    if (targetState !== null && holdsInitialDraft(targetState)) return;
    // Remove BEFORE the POST so a concurrent flush can't also send it.
    setActive({ queuedMessages: s.queuedMessages.filter((m) => m.queueId !== queueId) });
    void s.send(target.text, agentId, target.files, queuedSendOptions(target));
  },

  steerAllQueuedMessages: (conversationId) => {
    if (sideChatSettingsPending(conversationId)) return;
    const s = get();
    // Refused messages go first, in refusal order, however the rows were dragged.
    const own = inRefusalOrder(s.queuedMessages.filter((m) => m.conversationId === conversationId));
    if (own.length === 0 || holdsQueue(own, conversationId)) return;
    const state = setterForState(conversationId);
    if (state !== null && holdsInitialDraft(state)) return;
    // When the first one will be held for startup, the rest stay queued behind it.
    if (state !== null && wouldHoldSend(state)) {
      s.steerMessage(own[0]!.queueId);
      return;
    }
    // SDK buffers compact; Pi interrupts and Codex requires idle.
    // Drain their prefix first so compaction cannot interrupt those messages.
    const compactIndex =
      setterForState(conversationId)?.sessionHarness === "claude-sdk"
        ? -1
        : own.findIndex((m) => m.command === "compact");
    if (compactIndex === 0) {
      s.steerMessage(own[0]!.queueId);
      return;
    }
    const batch = compactIndex < 0 ? own : own.slice(0, compactIndex);
    if (batch.some((m) => (m.agentId ?? s.boundAgentId) === null)) return;
    const batchOrder = new Map(batch.map((m, index) => [m.queueId, index]));
    // Remove BEFORE the POSTs so a concurrent flush can't also send one.
    setActive({
      queuedMessages: s.queuedMessages.filter((m) => !batchOrder.has(m.queueId)),
    });
    for (const m of batch) {
      const agentId = m.agentId ?? s.boundAgentId;
      if (agentId === null) continue;
      void s.send(m.text, agentId, m.files, queuedSendOptions(m, batchOrder));
    }
  },

  interruptAndSendQueuedMessage: (queueId) => {
    const s = get();
    const target = s.queuedMessages.find((m) => m.queueId === queueId);
    // Stop interrupts only the visible conversation's turn.
    if (target === undefined || target.conversationId !== s.conversationId) return;
    if ((target.agentId ?? s.boundAgentId) === null) return;
    // Nothing runs server-side yet to interrupt, and stop() would ignore it.
    if (isTempConvId(target.conversationId)) return;
    // A send that needs its Retry goes by Retry, which starts its rate-limit budget afresh.
    if (target.requiresRetry || s.stopRequested) return;
    // Held queues leave the message queued and the turn running, since nothing could send.
    if (sideChatSettingsPending(target.conversationId)) return;
    if (holdsQueue(s.queuedMessages, target.conversationId)) return;
    const others = s.queuedMessages.filter((m) => m.queueId !== queueId);
    if (rateLimitHoldsQueue(others, target.conversationId, target.rateLimit?.order)) return;
    if (holdsInitialDraft(s)) return;
    const head = s.queuedMessages.find((m) => m.conversationId === target.conversationId);
    if (head !== undefined && head.queueId !== queueId)
      s.reorderQueuedMessage(queueId, head.queueId);
    // A finished turn with background work left takes the message now, like a flush.
    if (s.status !== "streaming" && s.sessionStatus !== "running") {
      get().maybeFlushQueuedHead();
      return;
    }
    // Once the interrupt is taken the session goes idle and the flush sends the head.
    get().stop();
  },

  clearQueuedMessages: (conversationId) => {
    const removed = get().queuedMessages.filter((m) => m.conversationId === conversationId);
    if (removed.length === 0) return removed;
    setActive((s) => ({
      queuedMessages: s.queuedMessages.filter((m) => m.conversationId !== conversationId),
    }));
    return removed;
  },

  restoreQueuedMessages: (taken) => {
    const conversationId = taken[0]?.conversationId;
    if (conversationId === undefined) return;
    // A resend deadline that passed while the queue was out missed its release timer.
    const now = Date.now();
    const messages = taken.map((m) =>
      m.rateLimit?.resendAt != null && m.rateLimit.resendAt <= now
        ? { ...m, rateLimit: { ...m.rateLimit, resendAt: null } }
        : m,
    );
    setActive((s) => {
      const at = s.queuedMessages.findIndex((m) => m.conversationId === conversationId);
      const index = at === -1 ? s.queuedMessages.length : at;
      return {
        queuedMessages: [
          ...s.queuedMessages.slice(0, index),
          ...messages,
          ...s.queuedMessages.slice(index),
        ],
      };
    });
    // Re-arm the side-chat watcher that dropped this queue when it emptied.
    get().maybeFlushQueuedHead(conversationId);
  },

  maybeFlushQueuedHead: (targetId) => {
    const target = queueTarget(get, targetId);
    if (target === null) return;
    const s = target.state;
    if (targetId !== undefined && targetId !== get().conversationId) {
      watchEntryQueue(targetId);
    }
    // Flush once the agent loop is free to take a turn. `waiting` is NOT busy:
    // the turn already ended and only background work (background shells /
    // sub-agents) outlives it, so the server accepts a new turn immediately —
    // mirror `shouldQueueSend`. Only the local send lifecycle (`streaming`) and
    // an actively `running` turn gate the flush. No agent → nothing to send to.
    if (
      s.conversationId === null ||
      sideChatSettingsPending(s.conversationId) ||
      s.boundAgentId === null ||
      s.sessionStatus === "running" ||
      holdsInitialDraft(s)
    ) {
      return;
    }
    if (s.status === "streaming") {
      // The queue waits for a send's latch (one message per turn), but a stranded latch
      // waits forever: clear it so the composer stops queueing too and drain below.
      // `flushBackgroundQueues` drives queues not drained here off server status.
      if (!sendLatchIsStranded(s)) return;
      // The stranded send still holds this conversation's chain link, so the
      // drain below would park on it for another SEND_CHAIN_MAX_WAIT_MS. Same
      // evidence, same conclusion: drop the link too. If that send ever does
      // settle, its `release` only clears an entry it still owns, so a fresh
      // chain started here is safe.
      sendChains.delete(s.conversationId);
      // Clear the latch on THIS conversation's entry only, alongside its status.
      target.write({ status: "idle", sendLatchedAt: null });
    }
    // Flush the FIRST message OF THE BOUND CONVERSATION (FIFO within it), not
    // the global array head. The queue is one flat array across conversations,
    // so an undrained message from another conversation can sit at index 0; a
    // head-only guard would let it block this conversation's messages forever.
    const head = sendableQueuedHead(s.queuedMessages, s.conversationId);
    if (head === null) return;
    // Remove it BEFORE the POST so a re-entrant flush can't double-send.
    target.write({ queuedMessages: s.queuedMessages.filter((m) => m.queueId !== head.queueId) });
    void s.send(head.text, head.agentId ?? s.boundAgentId, head.files, queuedSendOptions(head));
  },

  flushBackgroundQueues: () => {
    const s = get();
    forgetStaleBackgroundHostHolds(s.queuedMessages, s.conversationId);
    if (queryClient === null || s.queuedMessages.length === 0) return;

    // Conversations (other than the active one) that have a queued message.
    // The active conversation and watched side chats are owned by maybeFlushQueuedHead.
    const candidateIds = new Set(
      s.queuedMessages
        .map((m) => m.conversationId)
        .filter((id) => id !== s.conversationId && !entryDrainedQueues.has(id)),
    );
    if (candidateIds.size === 0) return;

    // Per-conversation status from the sidebar cache (kept live by the WS
    // /v1/sessions/updates overlay + poll), so we can tell whether a
    // navigated-away conversation is idle without its SSE stream. A conversation
    // scrolled past the loaded pages has no row here → treated as not-idle and
    // left for the foreground flush when the user navigates back to it.
    const statusById = new Map<string, string | undefined>();
    const hostOnlineById = new Map<string, boolean | null | undefined>();
    for (const [, data] of queryClient.getQueriesData<ConversationsInfiniteData>({
      queryKey: ["conversations"],
    })) {
      for (const page of data?.pages ?? []) {
        for (const row of page.data) {
          if (candidateIds.has(row.id) && !statusById.has(row.id)) {
            statusById.set(row.id, row.status);
            hostOnlineById.set(row.id, row.host_online);
          }
        }
      }
    }

    // One message per idle conversation per call: POSTing makes it busy, so the
    // next idle (via WS/poll) triggers this again for the next message (FIFO).
    const now = Date.now();
    for (const conversationId of candidateIds) {
      if (sideChatSettingsPending(conversationId)) continue;
      if (!releaseBackgroundHostHold(conversationId, hostOnlineById.get(conversationId), now)) {
        continue;
      }
      if (statusById.get(conversationId) !== "idle") continue;
      // The sidebar can still say idle while a compact control starts.
      const local = setterForState(conversationId);
      if (local !== null && holdsInitialDraft(local)) continue;
      if (
        local?.sessionHarness === "codex-native" ||
        local?.sessionHarness === "claude-sdk" ||
        local?.sessionHarness === "pi-native"
      ) {
        if (local.sessionStatus === "running") continue;
        if (local.status === "streaming") {
          if (!sendLatchIsStranded(local)) continue;
          // Recover the same stranded send state as the foreground flush.
          sendChains.delete(conversationId);
          setterFor(conversationId)({ status: "idle", sendLatchedAt: null });
        }
      }
      // Skip a conversation mid-POST or in its post-failure cooldown so a
      // persistent failure can't spin this into a tight retry loop (the effect
      // re-fires on every re-queue, and a failed POST leaves the row idle).
      if (backgroundFlushInFlight.has(conversationId)) continue;
      const cooldownUntil = backgroundFlushCooldownUntil.get(conversationId);
      if (cooldownUntil !== undefined && cooldownUntil > now) continue;
      const head = get().queuedMessages.find((m) => m.conversationId === conversationId);
      if (head === undefined || head.requiresRetry) continue;
      if (holdsQueue(get().queuedMessages, conversationId)) continue;
      const compactAgentId = head.agentId ?? local?.boundAgentId;
      if (head.command === "compact" && !compactAgentId) continue;

      // Remove BEFORE the work starts so a re-entrant trigger can't double-send.
      backgroundFlushInFlight.add(conversationId);
      // The sidebar saw the turn end and this starts the next: a stop waiting on that turn ends.
      cancelPendingInterrupt(conversationId);
      setterFor(conversationId)({ stopRequested: false });
      setActive((st) => ({
        queuedMessages: st.queuedMessages.filter((m) => m.queueId !== head.queueId),
      }));
      if (head.command === "compact") {
        conversationRegistry.acquire(conversationId);
        void s
          .send(head.text, compactAgentId!, head.files, queuedSendOptions(head))
          .finally(() => backgroundFlushInFlight.delete(conversationId));
        continue;
      }
      // Join the SAME send chain the foreground path uses for this
      // conversation. A queued message can hand off from the foreground flush
      // (send() → its chain) to here the moment the user navigates away, and
      // the two POST paths would otherwise race — a background postEvent could
      // overtake a foreground send() still awaiting its chain slot, delivering
      // out of FIFO order. Taking a slot here (wait before the upload/post,
      // release in finally) serializes every POST to this conversation across
      // both paths through one ordering primitive.
      const { waitForPrior, releaseSend } = enterSendChain(conversationId);
      // Upload any attachments, then post the message referencing their
      // server-assigned file_ids — the same two-phase sequence send() runs
      // (no combined endpoint exists: /resources/files stores the blob and
      // returns an id, /events posts a message that points at that id). Both
      // awaits sit under the one in-flight guard and the one catch, so a
      // failure in either phase re-queues and backs off together.
      //
      // No optimistic bubble — we're not viewing this conversation; it
      // re-hydrates from the snapshot on return. On failure re-queue at the
      // head (preserving this conversation's FIFO order) and set a cooldown so
      // the next trigger backs off instead of hammering a failing runner.
      let sandboxStatusAtPost: SandboxStatus | null | undefined;
      void (async () => {
        await waitForPrior();
        // A send refused for a rate limit while this one waited: wait behind it.
        if (rateLimitHoldsQueue(get().queuedMessages, conversationId, head.rateLimit?.order)) {
          throw new QueueHeldError();
        }
        if (rateLimitBudgetSpent(head.rateLimit)) throw new RateLimitBudgetSpentError();
        // Reuse prior successful uploads so cooldown-paced retries do not
        // orphan blobs that already landed.
        // A 429 from either request requeues the message below, so neither retries on its own.
        const fileBlocks = await uploadFileBlocks(conversationId, head.files ?? [], {
          retryRateLimited: false,
        });
        // The uploads may have outlasted that budget too.
        if (rateLimitBudgetSpent(head.rateLimit)) throw new RateLimitBudgetSpentError();
        const content: ContentBlock[] = [
          ...fileBlocks,
          ...(head.text.trim() ? [{ type: "input_text" as const, text: head.text }] : []),
        ];
        sandboxStatusAtPost = conversationRegistry.peek(conversationId)?.getState().sandboxStatus;
        await postEvent(
          conversationId,
          {
            type: "message",
            data: { role: "user", content, stable_id: head.stableId },
          },
          { holdWhenHostOffline: true, retryRateLimited: false },
        );
      })()
        .catch((err: unknown) => {
          if (err instanceof QueueHeldError) {
            queueBehindHold(head);
            return;
          }
          // Host still offline: hold again and retry after HOST_HOLD_RECHECK_MS, not on the
          // flush cooldown.
          if (err instanceof ApiError && err.code === HOST_OFFLINE_CODE) {
            if (
              head.sandboxStartDeadline !== undefined &&
              head.sandboxStartDeadline <= Date.now()
            ) {
              failSandboxHeldSend(conversationId, head, SANDBOX_HOLD_EXPIRED_MESSAGE);
              return;
            }
            scheduleBackgroundHostRecheck(conversationId, Date.now() + HOST_HOLD_RECHECK_MS);
            holdSendForHost(conversationId, describeSendFailure(err).message, head);
            return;
          }
          if (err instanceof ApiError && err.code === SANDBOX_STARTING_CODE) {
            const deadline = head.sandboxStartDeadline ?? Date.now() + SANDBOX_LAUNCH_MAX_WAIT_MS;
            if (deadline > Date.now()) {
              outdateSandboxFailure(sandboxStatusAtPost);
              holdSendForHost(conversationId, err.message, {
                ...head,
                sandboxStartDeadline: deadline,
              });
            } else {
              failSandboxHeldSend(conversationId, head, SANDBOX_HOLD_EXPIRED_MESSAGE);
            }
            return;
          }
          if (err instanceof RateLimitBudgetSpentError) {
            requeueRateLimited(head, spentRateLimit(), head.rateLimit);
            return;
          }
          // Rate limited: wait and retry on the same terms as a foreground send.
          if (err instanceof ApiError && err.status === 429) {
            requeueRateLimited(head, err, head.rateLimit);
            return;
          }
          // A sandbox-held resend that failed otherwise (the launch failed, say): resending
          // would only start another launch, so it waits for Retry and says why.
          if (head.sandboxStartDeadline !== undefined) {
            failSandboxHeldSend(conversationId, head, describeSendFailure(err).message);
            return;
          }
          // A rate-limit resend that failed otherwise may have arrived: it waits for Retry,
          // keeping its place. One only held behind another (never refused itself) keeps
          // the usual cooldown.
          const requeued =
            head.rateLimit === undefined || head.rateLimit.retries === 0
              ? head
              : {
                  ...head,
                  rateLimit: { ...head.rateLimit, resendAt: null, failed: true as const },
                  requiresRetry: true,
                };
          backgroundFlushCooldownUntil.set(
            conversationId,
            Date.now() + BACKGROUND_FLUSH_COOLDOWN_MS,
          );
          setActive((st) => {
            const idx = st.queuedMessages.findIndex((m) => m.conversationId === conversationId);
            const at = idx === -1 ? st.queuedMessages.length : idx;
            return {
              queuedMessages: [
                ...st.queuedMessages.slice(0, at),
                requeued,
                ...st.queuedMessages.slice(at),
              ],
            };
          });
        })
        .finally(() => {
          backgroundFlushInFlight.delete(conversationId);
          // Hand the chain to the next POST (foreground or background) so it
          // can start its own network work in submission order.
          releaseSend();
        });
    }
  },

  clearSideChatToOpen: () => {
    useChatStore.setState({ sideChatToOpen: null });
  },
  openSideChatWithDraft: (childSessionId, draft, parentId) => {
    useChatStore.setState((s) => ({
      sideChatToOpen: { childId: childSessionId, parentId },
      sideChatDrafts: draft ? { ...s.sideChatDrafts, [childSessionId]: draft } : s.sideChatDrafts,
    }));
  },
  updateSideChatComposer: (childSessionId, mutate) => {
    useChatStore.setState((s) => ({
      sideChatComposers: {
        ...s.sideChatComposers,
        [childSessionId]: mutate(s.sideChatComposers[childSessionId] ?? EMPTY_SIDE_CHAT_COMPOSER),
      },
    }));
  },
  requestSideChatFocus: (childSessionId) => {
    useChatStore
      .getState()
      .updateSideChatComposer(childSessionId, (current) => ({ ...current, autoFocus: true }));
  },
  clearSideChatComposer: (childSessionId) => {
    useChatStore.setState((s) => {
      if (!(childSessionId in s.sideChatComposers)) return {};
      return {
        sideChatComposers: Object.fromEntries(
          Object.entries(s.sideChatComposers).filter(([key]) => key !== childSessionId),
        ),
      };
    });
  },
  clearSideChatDraft: (childSessionId) => {
    useChatStore.setState((s) => {
      if (!(childSessionId in s.sideChatDrafts)) return {};
      return {
        sideChatDrafts: Object.fromEntries(
          Object.entries(s.sideChatDrafts).filter(([key]) => key !== childSessionId),
        ),
      };
    });
  },
  send: async (text, agentId, files, opts) => {
    if (!agentId) {
      throw new Error("chatStore.send: no agentId");
    }
    // Target session: an explicit pin (navigate-first background POST) overrides
    // the visible conversation, so a send whose session was created while the
    // user moved to another chat still lands on the right one, not the one on
    // screen. `pinnedSetter` routes every write for this send there.
    const pinnedId = opts?.pinnedConversationId ?? null;
    const pinnedSetter: typeof setActive = pinnedId === null ? setActive : setterFor(pinnedId);
    const pinnedState = pinnedId === null ? get() : setterForState(pinnedId);
    const retryId = opts?.external ? null : (pinnedState?.pendingRetryStableId ?? null);
    const restoredDraft = opts?.external ? null : (pinnedState?.restoredSendDraft ?? null);
    // Submitting consumes what the composer held, a restored failed send
    // included: drop its tracker too, or delivery evidence for that send could
    // later retract a NEW draft that merely repeats the same text.
    if ((retryId !== null || restoredDraft !== null) && opts?.retryOfParkedUpload !== true) {
      pinnedSetter({ pendingRetryStableId: null, restoredSendDraft: null });
    }
    // A restored failed send keeps its stable id only when resent untouched:
    // the server persists a web send under that id and dedupes a repeat, so an
    // edited body under the old id would run without ever being persisted.
    const reusableRetryId =
      retryId !== null &&
      restoredSendDraftUnchanged(restoredDraft, retryId, text, files, opts?.replyDraft)
        ? retryId
        : null;
    // An untouched retry of a send the server refused goes out under the id of
    // an item the transcript already holds, so that item cannot prove THIS
    // attempt was delivered: the refusal stands until a live acknowledgement.
    const retriesRefusedSend = opts?.external
      ? opts.retriesRefused === true
      : reusableRetryId !== null &&
        restoredDraft !== null &&
        restoredDraft.stableId === reusableRetryId &&
        restoredDraft.serverRefused === true;
    const stableId = opts?.stableId ?? reusableRetryId ?? randomUUID().replace(/-/g, "");
    opts?.onStableId?.(stableId);
    // Sending while a response is already streaming is allowed — the
    // session API queues item-typed events and the server delivers them
    // into the running task's inbox. Keep `activeResponse` untouched in
    // that case so the in-flight bubble keeps its "streaming" lifecycle
    // until its own `response.completed` arrives.
    //
    // `reusePendingTempId` is the navigate-first first turn: the entry was
    // pre-set to "streaming" by `beginLocalConversation` (for the create-window
    // shimmer) but has no `sendLatchedAt`. Treat it as NOT-already-streaming so
    // this send arms the latch and owns the failure-settle — otherwise a failed
    // first turn would strand the conversation in "streaming" with no watchdog.
    // A codex `/side` command is forked into its own side chat: it gets no
    // bubble here, and this session must not latch into "Working…" either —
    // nothing runs here, so nothing would ever arrive to clear it.
    // Only the native-fork harness (Codex) routes `/side` through `send` as
    // plaintext — the runner forks in-process. Generic harnesses intercept
    // `/side` in the composer and call the server side-chat endpoint instead, so
    // their `/side` text never reaches `send`.
    const opensSideChat =
      usesNativeSideChatFork(get().sessionHarness) && isSideChatCommand(text.trim());
    const targetState = pinnedId === null ? get() : setterForState(pinnedId);
    const compacts =
      opts?.command === "compact" || isCompactControl(targetState?.sessionHarness, text, files);
    if (compacts && rejectBusyCompact(pinnedId ?? get().conversationId)) {
      opts?.onError?.("Compact is disabled while a chat is in progress");
      return;
    }
    // Nothing may overtake a first message still held for startup: queue behind it.
    if (
      !compacts &&
      !opts?.reusePendingTempId &&
      targetState !== null &&
      holdsInitialDraft(targetState)
    ) {
      const target = pinnedId ?? get().conversationId;
      if (opts?.onError !== undefined) {
        // Callers with their own failure handling take the message back, e.g. the queue.
        opts.onError("This session is still starting. Try again once it has started.");
      } else if (target !== null) {
        // Queue it behind the held message, in the session it was meant for.
        queueSeq += 1;
        const queuedFor = target === get().conversationId ? get() : setterForState(target);
        const queuedAgentId = queuedFor?.boundAgentId ?? agentId;
        setActive((s) => ({
          queuedMessages: [
            ...s.queuedMessages,
            {
              queueId: `q_${queueSeq}`,
              text,
              stableId,
              conversationId: target,
              agentId: queuedAgentId,
              ...(files && files.length > 0 ? { files } : {}),
              ...(opts?.replyDraft ? { replyDraft: opts.replyDraft } : {}),
            },
          ],
        }));
      }
      return;
    }
    if (opensSideChat) {
      useChatStore.setState({ awaitingSideChatFor: pinnedId ?? get().conversationId });
    }
    const skipPendingBubble = opensSideChat || compacts;
    const initialDraft =
      opts?.reusePendingTempId != null
        ? targetState?.pendingUserMessages.find((p) => p.tempId === opts.reusePendingTempId)
            ?.initialDraft
        : !skipPendingBubble && targetState && wouldHoldSend(targetState)
          ? { text, files: files ?? [] }
          : undefined;
    // Non-native sends persist at POST time, so only a native session leaves
    // the bubble pending until the agent actually reads it.
    const sentMidTurn =
      targetState?.isNativeTerminalSession === true && targetState.sessionStatus === "running";
    const alreadyStreaming =
      opts?.reusePendingTempId != null
        ? false
        : pinnedId === null
          ? get().status === "streaming"
          : setterForState(pinnedId)?.status === "streaming";
    if (!alreadyStreaming && !opensSideChat) {
      // A new turn from an idle or waiting session supersedes a stop waiting on the last one.
      const startsTurn = targetState?.sessionStatus !== "running";
      const stopTarget = pinnedId ?? get().conversationId;
      if (startsTurn && stopTarget !== null) cancelPendingInterrupt(stopTarget);
      // Latch on the SAME entry as `status`, in one patch, so they can't
      // diverge — a new chat buffers both on root and `adoptPreSessionState`
      // moves them onto the entry together.
      pinnedSetter({
        status: "streaming",
        activeResponse: null,
        sendLatchedAt: Date.now(),
        sendLatchSeenRunning: null,
        ...(startsTurn ? { stopRequested: false } : {}),
      });
    }

    // Push to `pendingUserMessages` BEFORE the POST so the bubble
    // renders immediately AND so `session.input.consumed` finds an
    // entry to promote even if the SSE event races ahead of the POST
    // response (separate TCP connections; either can resolve first).
    // FIFO promotion in the consumed handler matches this pending
    // entry to the eventual server item id.
    // Reuse a bubble already on the entry (navigate-first flow) rather than
    // mint a new one, so the message the user has already seen isn't duplicated.
    const reuseTempId = opts?.reusePendingTempId ?? null;
    let tempId: string;
    if (reuseTempId !== null) {
      tempId = reuseTempId;
    } else if (opts?.rateLimitRetries?.order !== undefined) {
      // A rate-limited message going again keeps its transcript bubble rather than remounting it.
      tempId = rateLimitedBubbleId(stableId);
    } else {
      pendingSeq += 1;
      tempId = `pend_${pendingSeq}`;
    }
    const content = pendingMessageContent(text, files);
    const selfAuthor = getCurrentAuthorId();
    if (reuseTempId === null) {
      pinnedSetter((s) => ({
        pendingUserMessages: skipPendingBubble
          ? s.pendingUserMessages
          : [
              ...s.pendingUserMessages,
              {
                tempId,
                stableId,
                content,
                ...(initialDraft ? { initialDraft } : {}),
                createdAtS: Math.floor(Date.now() / 1000),
                ...(selfAuthor !== null ? { author: selfAuthor } : {}),
                ...(sentMidTurn ? { sentMidTurn } : {}),
              },
            ],
        // A new turn does NOT supersede the background-shell tally: shells
        // launched in an earlier turn keep running across the turn boundary, so
        // the composer pill must stay lit alongside the "Working…" shimmer rather
        // than blink off the moment the user sends. The count is sticky (see the
        // `session_status` handler) and the next Stop hook re-reports it
        // authoritatively. Only the parked-dialog reason clears — a fresh send is
        // not parked on a dialog.
        blockedOn: null,
      }));
    } else {
      pinnedSetter((s) => ({
        pendingUserMessages: s.pendingUserMessages.map((p) =>
          p.tempId === tempId ? { ...p, stableId } : p,
        ),
      }));
    }

    // Pin the destination before joining the send chain: a stalled prior
    // send can delay this POST past a session switch, and resolving the
    // target afterward would leak the message into the now-active session.
    // An explicit pin (navigate-first background POST) wins over the visible id.
    const submitConversationId = pinnedId ?? get().conversationId;
    // The run's Stop in progress, which this message ends once the session takes it.
    const endPlanStop = supersedePlanStop(submitConversationId);
    // Only the composer on screen takes back a send cut off by a reload (see
    // `unsentSendToRestore`); a side chat posts to its child beside the parent.
    const sentOnScreen = pinnedId === null || pinnedId === get().conversationId;

    // Take our place in THIS conversation's send chain: wait for its prior
    // send's network work, then hand off to the next via `releaseSend` in the
    // finally below. This serializes POSTs in submission order without delaying
    // the optimistic bubble rendered above. The wait is bounded (see
    // `enterSendChain`), so a stalled prior send can't queue this one forever.
    const { waitForPrior, rekey, releaseSend } = enterSendChain(submitConversationId);

    // The session this send actually posts to, once resolved. Read in the
    // catch to decide whether a failure may touch the active session's UI.
    let postedSessionId: string | null = null;
    // Whether this attempt reached its POST: a failure before it can't have been delivered.
    let posting = false;
    // A parked message keeps its reload-recovery record until Remove or Retry settles it.
    let keepUnsentRecord = false;
    let initialDispatched = false;
    const initialSendPending = () => {
      const id = postedSessionId ?? submitConversationId;
      const state = id === null ? get() : setterForState(id);
      return state?.pendingUserMessages.some((p) => p.tempId === tempId && p.initialDraft);
    };

    // Composer sends only: Cancel stops the upload and, before the fence below, parks the message.
    const interactive = !opts?.external;
    const uploadAbort = new AbortController();
    // Only a send that can park keeps its uploads private; an owner's retry must reuse them.
    const deferPublish =
      !opts?.external && opts?.onError === undefined && initialDraft === undefined;
    const uploads = {
      uploading: false,
      cancelled: false,
      file: undefined as File | undefined,
      /** Resources this attempt's batch created, which Remove may delete; reuses are not included. */
      owned: [...(opts?.inheritedUploads ?? [])] as OwnedUpload[],
    };
    const uploadKeyOf = (file: File) => uploadProgressKey(tempId, pendingFileIdOf(file));
    const cancelUpload = () => {
      if (posting) return;
      uploads.cancelled = true;
      uploadAbort.abort();
    };
    const endProgress = () => {
      for (const file of files ?? []) endUploadProgress(uploadKeyOf(file));
    };

    let sandboxStatusAtPost: SandboxStatus | null | undefined;
    inFlightSends.set(stableId, false);
    try {
      await waitForPrior();
      opts?.signal?.throwIfAborted();
      if (initialDraft && !initialSendPending()) return;
      // `rekey` runs INSIDE the call, the moment `createSession` returns and
      // before the new id is published — a send issued during the bind would
      // otherwise resolve that id, find an empty chain, and overtake this POST.
      const sessionId = await ensureBoundSession(
        agentId,
        get,
        opts,
        submitConversationId,
        rekey,
        text,
      );
      postedSessionId = sessionId;
      // An automatic resend whose time budget ran out while it waited goes no further.
      if (!opts?.external && rateLimitBudgetSpent(opts?.rateLimitRetries)) {
        throw new RateLimitBudgetSpentError();
      }
      // An earlier send to this session (the one a new chat just created included) was
      // refused for a rate limit while this one waited its turn: wait behind it.
      if (
        !opts?.external &&
        (opts?.onError === undefined || opts?.rateLimitRetries !== undefined) &&
        rateLimitHoldsQueue(get().queuedMessages, sessionId, opts?.rateLimitRetries?.order)
      ) {
        throw new QueueHeldError();
      }
      // Until this send settles, the server may hold the message without persisting
      // it, so keep its text where a reload can find it (see `unsentSendToRestore`).
      // Only once identity names the sender: unlike `getCurrentAuthorId`, this id
      // tells the single-user `local` viewer apart from one not yet resolved.
      const senderId = getCurrentUserId();
      if (!compacts && sentOnScreen && senderId !== null && text.trim() && !opts?.external) {
        rememberUnsentSend(sessionId, {
          stableId,
          text,
          authorId: senderId,
          ...(opts?.replyDraft ? { replyDraft: opts.replyDraft } : {}),
        });
      }
      if (initialDraft && !(await waitForInitialDispatch(sessionId, tempId))) return;

      if (compacts) {
        // Compact controls emit turn status edges, but no user
        // message acknowledgement. Keep the send latch without a pending bubble.
        if (initialDraft) {
          // A held first message's fence: a compact shows no bubble, so drop the one it took.
          setterFor(sessionId)((s) => ({
            pendingUserMessages: s.pendingUserMessages.filter((p) => p.tempId !== tempId),
          }));
          initialDispatched = true;
        }
        posting = true;
        // Like a message, a 429 requeues the compact, which resends on its own.
        await postEvent(sessionId, { type: "compact", data: {} }, { retryRateLimited: false });
        queryClient?.invalidateQueries({ queryKey: ["conversations"] });
        return;
      }

      // Upload any attached files and build the real content blocks with
      // server-assigned file_ids (input_image for images, input_file
      // otherwise). Plain text (if any) appended last. uploadFileBlock reuses
      // a prior successful upload of the same File so a retry after a
      // post-phase failure doesn't re-upload — and orphan — blobs that landed.
      if (interactive) {
        for (const file of files ?? []) {
          beginUploadProgress(uploadKeyOf(file), {
            name: attachmentFilename(file),
            size: file.size,
            cancel: cancelUpload,
          });
        }
      }
      uploads.uploading = true;
      const fileBlocks = await unlessAborted(
        uploadFileBlocks(sessionId, files ?? [], {
          signal: uploadAbort.signal,
          onFileStart: (file) => {
            uploads.file = file;
          },
          onUploaded: (file, block) => {
            uploads.owned.push({ file, block });
          },
          reuse: new Map(
            (opts?.inheritedUploads ?? []).map((upload) => [upload.file, upload.block]),
          ),
          deferPublish,
          onProgress: (file, loaded, total) =>
            reportUploadProgress(uploadKeyOf(file), loaded, total),
        }),
        opts?.signal,
      );
      uploads.uploading = false;
      // Only a failure, or a Cancel while an upload runs, names a file; later stops name the message.
      uploads.file = undefined;
      const serverContent: ContentBlock[] = [
        ...fileBlocks,
        ...(text.trim() ? [{ type: "input_text" as const, text }] : []),
      ];
      if (initialDraft && !initialSendPending()) return;
      opts?.signal?.throwIfAborted();
      // A Cancel stops waiting on the hook, so the message can't stay stuck behind it.
      const heldBack = opts?.beforePost
        ? await unlessAborted(opts.beforePost(), uploadAbort.signal)
        : null;
      opts?.signal?.throwIfAborted();
      if (uploads.cancelled) throw new DOMException(UPLOAD_CANCELLED_MESSAGE, "AbortError");
      if (heldBack !== null) throw new Error(heldBack);
      // The uploads may have outlasted an automatic resend's budget too.
      if (!opts?.external && rateLimitBudgetSpent(opts?.rateLimitRetries)) {
        throw new RateLimitBudgetSpentError();
      }

      // Promote "pending:<filename>" to real file_ids. Claude-native's
      // session.input.consumed is text-only (transcript round-trip
      // drops input_image blocks), so the consumed handler falls back
      // to the pending file blocks — they must already carry real ids.
      //
      // Targets the session this send posted to, not the visible one: the
      // upload can outlive a switch away, and leaving the bubble on
      // `pending:<filename>` ids means the consumed fallback commits those
      // placeholders as if they were real attachments.
      if (fileBlocks.length > 0) {
        setterFor(sessionId)((s) => ({
          pendingUserMessages: s.pendingUserMessages.map((p) =>
            p.tempId === tempId ? { ...p, content: serverContent } : p,
          ),
        }));
      }

      if (initialDraft) {
        // From this point Interrupt belongs to the runner, not the local draft.
        setterFor(sessionId)((s) => ({
          pendingUserMessages: s.pendingUserMessages.map((p) =>
            p.tempId === tempId ? { ...p, initialDraft: undefined } : p,
          ),
          status: "streaming",
          sendLatchedAt: Date.now(),
          sendLatchSeenRunning: null,
        }));
        initialDispatched = true;
      }
      // The fence: no await since the cancel check above, so Cancel can't race the POST.
      endProgress();
      // Only a message that is going to the server publishes its uploads for reuse.
      publishUploads(sessionId, uploads.owned);
      posting = true;
      const postResult = await withStillSendingMark(sessionId, tempId, () => {
        sandboxStatusAtPost = conversationRegistry.peek(sessionId)?.getState().sandboxStatus;
        const post = postEvent(
          sessionId,
          {
            type: "message",
            data: {
              role: "user",
              content: serverContent,
              stable_id: stableId,
            },
          },
          // A 429 requeues the message, which resends on its own (`requeueRateLimited`).
          { holdWhenHostOffline: true, retryRateLimited: false },
        );
        // Given up on while out, it may still be accepted: the caller hears of that.
        post.then(
          (result) => {
            if (opts?.signal?.aborted && !result.denied) opts.onAcceptedLate?.();
          },
          () => {},
        );
        return unlessAborted(post, opts?.signal);
      });
      // Policy denied the input — the server returned immediately
      // without starting a turn or persisting the user message, so
      // no session.input.consumed will reconcile this exact optimistic
      // bubble. Settle local state from the POST response instead of
      // depending on the live stream being connected.
      if (postResult.denied) {
        opts?.onDenied?.();
        // Target the session this send posted to: the user may have navigated
        // away while the POST was open, and settling the VISIBLE conversation
        // would clobber an unrelated chat's composer state.
        setterFor(sessionId)((s) => {
          const patch: Partial<ChatState> = {
            pendingUserMessages: s.pendingUserMessages.filter((p) => p.tempId !== tempId),
          };
          if (!alreadyStreaming) {
            patch.status = "idle";
            patch.sessionStatus = "idle";
            patch.backgroundTaskCount = 0;
            patch.backgroundTasks = [];
            patch.backgroundAgents = [];
          }
          return patch;
        });
      } else {
        endPlanStop();
        noteFirstInputAccepted(sessionId, text);
        // POST accepted: the server can now account for this message
        // (native: pending_inputs replay until the round-trip commits it;
        // non-native: already persisted). Mark the bubble settled — that is
        // what releases this conversation's entry for eviction, since the
        // server can now replay it. The bubble keeps rendering until its
        // consumed event pops it.
        setterFor(sessionId)((s) => ({
          // A command whose receipt beat this reply is already in the transcript.
          pendingUserMessages:
            postResult.pendingId && s.settledCommandIds.includes(postResult.pendingId)
              ? s.pendingUserMessages.filter((p) => p.tempId !== tempId)
              : s.pendingUserMessages.map((p) =>
                  p.tempId === tempId
                    ? {
                        ...p,
                        posted: true,
                        ...(postResult.pendingId ? { pendingId: postResult.pendingId } : {}),
                      }
                    : p,
                ),
          settledShellInputs: s.settledShellInputs.map((entry) =>
            entry.tempId === tempId && postResult.pendingId
              ? { ...entry, pendingId: postResult.pendingId }
              : entry,
          ),
        }));
      }
      // Note: native-terminal messages return a `pending_id`, but the
      // optimistic bubble deliberately keeps its client temp id as its
      // stable React key — swapping it to the server id mid-send forces
      // a bubble remount (a visible flink). The eventual
      // `pendingId` links it to a later receipt without changing the React key.
      // Refresh the sidebar without waiting for the 4 s `useConversations`
      // poll — picks up server-side title auto-gen and any runner_id /
      // status transitions that happen during the turn.
      queryClient?.invalidateQueries({ queryKey: ["conversations"] });
    } catch (err) {
      if (initialDraft && !initialDispatched && !initialSendPending()) return;
      const sandboxStarting = err instanceof ApiError && err.code === SANDBOX_STARTING_CODE;
      const sandboxStartDeadline =
        opts?.sandboxStartDeadline ??
        (sandboxStarting ? Date.now() + SANDBOX_LAUNCH_MAX_WAIT_MS : undefined);
      const sandboxHoldExpired =
        sandboxStartDeadline !== undefined && sandboxStartDeadline <= Date.now();
      const failure = describeSendFailure(err);
      const { code, throttled } = failure;
      const message =
        sandboxHoldExpired &&
        (sandboxStarting || (err instanceof ApiError && err.code === HOST_OFFLINE_CODE))
          ? SANDBOX_HOLD_EXPIRED_MESSAGE
          : failure.message;
      endProgress();
      // A stop counts only when the upload itself was aborted: a press during the cleanup of a
      // real failure must not replace that failure's reason.
      const cancelled =
        uploads.cancelled && (err as { name?: unknown } | null)?.name === "AbortError";
      // A failed batch removed what it created; what came from an earlier attempt stays owned.
      if (uploads.uploading) uploads.owned = [...(opts?.inheritedUploads ?? [])];
      if (opts?.external && !posting) {
        // Never posted (held back, or its upload failed or was stopped): drop only this
        // attempt's bubble and latch. A turn seen starting since isn't this send's to end.
        const target = postedSessionId ?? submitConversationId;
        (target === null ? setActive : setterFor(target))((s) => ({
          pendingUserMessages: s.pendingUserMessages.filter((p) => p.tempId !== tempId),
          ...(!alreadyStreaming && s.sessionStatus !== "running" && s.activeResponse === null
            ? { status: "idle" as const, sendLatchedAt: null, sendLatchSeenRunning: null }
            : {}),
        }));
        opts.onError?.(message, true);
        return;
      }
      // A codex `/side` that armed the side-chat latch (line ~2103) but then
      // failed — e.g. the host is too old and the server refused — must disarm
      // it, or the next sub-agent created under this parent would wrongly open
      // as a side-chat tab. Clear only our own arm: a newer `/side` re-arm or a
      // `session_created` that already consumed the latch must not be clobbered.
      if (opensSideChat && get().awaitingSideChatFor === submitConversationId) {
        useChatStore.setState({ awaitingSideChatFor: null });
      }
      // A caller that owns its own failure UX (e.g. a codex `/side`, whose error
      // belongs to the side-chat tab, not the parent chat) takes the message and
      // suppresses the default surfacing below — no restored draft, no error
      // block in the parent transcript. The bubble rollback + status settle still
      // run so the parent isn't left mid-send.
      // The host is offline and the server recorded nothing: queue the message
      // ahead of this conversation's others and send it once the host is back.
      const holdTarget = postedSessionId ?? submitConversationId;
      // Not an external send: its outbox keeps it, and this queue is the composer's.
      const heldForHost =
        !opts?.external &&
        err instanceof ApiError &&
        (err.code === HOST_OFFLINE_CODE || sandboxStarting) &&
        !sandboxHoldExpired &&
        holdTarget !== null;
      // Switching refusal reasons must not reset the sandbox's overall wait budget.
      const priorSandboxHold =
        opts?.sandboxStartDeadline === undefined
          ? {}
          : { sandboxStartDeadline: opts.sandboxStartDeadline };
      // A send refused before keeps its retries so far and its place among the refused.
      const prior = opts?.rateLimitRetries;
      const priorRateLimit =
        prior?.order !== undefined
          ? { rateLimit: { ...prior, order: prior.order, resendAt: null } }
          : {};
      // A sandbox-held resend that failed otherwise fails like any queued send (its onError);
      // the timer must not resend it.
      if (
        opts?.sandboxStartDeadline !== undefined &&
        !heldForHost &&
        !(err instanceof QueueHeldError) &&
        !(err instanceof RateLimitBudgetSpentError) &&
        throttled !== true &&
        holdTarget !== null
      ) {
        clearSandboxHoldRetry(holdTarget);
      }
      if (heldForHost) {
        if (sandboxStarting) outdateSandboxFailure(sandboxStatusAtPost);
        holdSendForHost(holdTarget, message, {
          ...priorSandboxHold,
          ...priorRateLimit,
          ...(sandboxStartDeadline !== undefined ? { sandboxStartDeadline } : {}),
          text,
          stableId,
          ...(agentId ? { agentId } : {}),
          ...(files && files.length > 0 ? { files } : {}),
          ...(opts?.replyDraft ? { replyDraft: opts.replyDraft } : {}),
          ...(sentOnScreen ? {} : { offScreen: true }),
        });
      }
      // A 429 refused the POST before the session saw it, so a resend can't duplicate it: the
      // composer's and the queue's sends wait in the queue and go again on their own. Past the
      // retry budget the message stays queued for the user's Retry, with a calm notice.
      const rateLimitedHere =
        throttled === true &&
        posting &&
        !opts?.external &&
        !heldForHost &&
        holdTarget !== null &&
        !(initialDraft !== undefined && !initialDispatched) &&
        (opts?.onError === undefined || opts?.rateLimitRetries !== undefined);
      if (rateLimitedHere && holdTarget !== null && err instanceof ApiError) {
        queueSeq += 1;
        requeueRateLimited(
          {
            ...priorSandboxHold,
            queueId: `q_${queueSeq}`,
            conversationId: holdTarget,
            text,
            stableId,
            ...(opts?.command ? { command: opts.command } : {}),
            ...(agentId ? { agentId } : {}),
            ...(files && files.length > 0 ? { files } : {}),
            ...(opts?.replyDraft ? { replyDraft: opts.replyDraft } : {}),
            ...(sentOnScreen ? {} : { offScreen: true }),
          },
          err,
          opts?.rateLimitRetries,
        );
      }
      const waitsBehindHold = err instanceof QueueHeldError && holdTarget !== null;
      if (waitsBehindHold) {
        queueSeq += 1;
        queueBehindHold({
          ...priorSandboxHold,
          ...priorRateLimit,
          queueId: `q_${queueSeq}`,
          conversationId: holdTarget,
          text,
          stableId,
          ...(opts?.command ? { command: opts.command } : {}),
          ...(agentId ? { agentId } : {}),
          ...(files && files.length > 0 ? { files } : {}),
          ...(opts?.replyDraft ? { replyDraft: opts.replyDraft } : {}),
          ...(sentOnScreen ? {} : { offScreen: true }),
        });
      }
      // Its rate-limit budget ran out while it waited: it stays queued for the user's Retry.
      const budgetSpent = err instanceof RateLimitBudgetSpentError && holdTarget !== null;
      if (budgetSpent) {
        queueSeq += 1;
        requeueRateLimited(
          {
            ...priorSandboxHold,
            queueId: `q_${queueSeq}`,
            conversationId: holdTarget,
            text,
            stableId,
            ...(opts?.command ? { command: opts.command } : {}),
            ...(agentId ? { agentId } : {}),
            ...(files && files.length > 0 ? { files } : {}),
            ...(opts?.replyDraft ? { replyDraft: opts.replyDraft } : {}),
            ...(sentOnScreen ? {} : { offScreen: true }),
          },
          spentRateLimit(),
          opts?.rateLimitRetries,
        );
      }
      const callerHandlesError =
        heldForHost ||
        rateLimitedHere ||
        waitsBehindHold ||
        budgetSpent ||
        opts?.onError !== undefined;
      // An external send hears of the failure below, once it's known.
      if (!heldForHost && !rateLimitedHere && !waitsBehindHold && !budgetSpent && !opts?.external) {
        opts?.onError?.(message);
      }
      // Hand the failed message back to the composer so the user can retry it —
      // a failed send has no server-side record, so nothing else would restore
      // it. Keyed by the session it was meant for, so it lands in the right
      // composer even after a switch away. Written to that conversation's entry
      // (`failedSendDraft` is conversation-scoped); the composer reads whichever
      // conversation is active and guards on the id before restoring.
      const draftSessionId = postedSessionId ?? submitConversationId;
      // A first message that never left the browser goes back to the composer;
      // what was queued behind it waits for an explicit retry rather than going first.
      if (initialDraft && !initialDispatched && draftSessionId !== null) {
        suspendQueuedMessages(draftSessionId);
      }
      // A coded error confirms refusal; a transport failure leaves delivery
      // unknown unless this retries a previously refused send.
      const answeredWithRefusal = err instanceof ApiError && err.code !== null;
      let serverRefused = answeredWithRefusal || retriesRefusedSend;
      // What this attempt itself shows, for an external send's caller: a coded answer after
      // forwarding (a lost runner) doesn't prove the runner never got it.
      let refusedByServer = provesNotDelivered(err);
      // Failing before its POST, this attempt can't have reached the runner.
      let refusedThisAttempt = refusedByServer || !posting;
      const draftState =
        draftSessionId === null ? get() : (setterForState(draftSessionId) ?? get());
      // A send whose owner already handles failure (its onError, a held first message, an
      // external send) keeps the ordinary failure path. Any other send stopped during its upload
      // (failed, or cancelled) keeps its message on its bubble until the user retries or removes it.
      const owned =
        opts?.onError !== undefined ||
        heldForHost ||
        opts?.external === true ||
        (initialDraft !== undefined && !initialDispatched);
      // Parking is the upload phase's owner only: once the POST starts, the ordinary send path owns it.
      const parkable =
        !owned &&
        (cancelled || (uploads.uploading && opts?.signal?.aborted !== true)) &&
        draftSessionId !== null &&
        (files?.length ?? 0) > 0;
      const parkedEntry = parkable
        ? (draftState.pendingUserMessages.find((p) => p.tempId === tempId) ?? {
            tempId,
            content,
            createdAtS: Math.floor(Date.now() / 1000),
          })
        : undefined;
      // A live `session_input_consumed` for this very attempt proves the runner
      // took it, whatever became of the POST's answer.
      let deliveredDespiteFailure = inFlightSends.get(stableId) === true;
      let unsettled = false;
      if (
        !deliveredDespiteFailure &&
        !serverRefused &&
        draftSessionId !== null &&
        hasCommittedItem(draftState.blocks, stableId)
      ) {
        // Only a snapshot can have put the item in the transcript, and it may
        // predate the runner's verdict (the server persists before it forwards).
        // The server records a rejection before answering the POST, so a fresh
        // snapshot settles it; if that fetch fails too, the draft comes back
        // unsettled and the next live acknowledgement or snapshot decides.
        const verdict = await boundedSendVerdict(draftSessionId, stableId, opts?.signal);
        // The acknowledgement may have landed while that fetch was out; it
        // outranks whatever the fetch said or failed to say.
        if (inFlightSends.get(stableId) === true) deliveredDespiteFailure = true;
        else if (verdict === "refused") {
          serverRefused = true;
          refusedByServer = true;
          refusedThisAttempt = true;
        } else if (verdict === "delivered") deliveredDespiteFailure = true;
        else {
          unsettled = true;
          refusedThisAttempt = refusedByServer;
        }
      }
      // A coded 5xx can be the runner's own rejection, which the server records first.
      if (
        opts?.external &&
        answeredWithRefusal &&
        !refusedThisAttempt &&
        !retriesRefusedSend &&
        !deliveredDespiteFailure &&
        draftSessionId !== null &&
        (await boundedSendVerdict(draftSessionId, stableId, opts?.signal)) === "refused" &&
        inFlightSends.get(stableId) !== true
      ) {
        refusedByServer = true;
        refusedThisAttempt = true;
      }
      if (inFlightSends.get(stableId) === true) deliveredDespiteFailure = true;
      if (!heldForHost && opts?.external && !deliveredDespiteFailure) {
        opts.onError?.(message, refusedThisAttempt);
      }
      if (
        !callerHandlesError &&
        !deliveredDespiteFailure &&
        !parkable &&
        draftSessionId !== null &&
        (text.trim() !== "" || (files?.length ?? 0) > 0)
      ) {
        setterFor(draftSessionId)({
          failedSendDraft: {
            conversationId: draftSessionId,
            text,
            files: files ?? [],
            stableId,
            serverRefused,
            ...(unsettled ? { unsettled: true } : {}),
            ...(opts?.replyDraft ? { replyDraft: opts.replyDraft } : {}),
          },
        });
      }
      // Settle the conversation this send targeted, wherever the user is now:
      // its bubble must roll back and its status must not stay "streaming"
      // forever. Target `postedSessionId ?? submitConversationId` (mirroring the
      // draft restore above): a bind failure throws before `postedSessionId` is
      // assigned, but the pin/submit id already names the session — so a failed
      // navigate-first first turn settles the REAL new session, not whatever
      // chat the user has since switched to. Null id (the landing composer's own
      // failure) falls back to the active conversation.
      const failTarget = postedSessionId ?? submitConversationId;
      const failSet = failTarget === null ? setActive : setterFor(failTarget);
      const failGet = (): ChatState =>
        failTarget === null ? get() : (setterForState(failTarget) ?? get());
      let parked: PendingUserMessage | null = null;
      if (parkable && parkedEntry !== undefined && failTarget !== null) {
        keepUnsentRecord = true;
        const parkedIn = failTarget;
        // Retry and Remove each act once, whichever comes first.
        let settled = false;
        const failedFile = uploads.file;
        const ownedUploads = [...uploads.owned];
        parked = {
          ...parkedEntry,
          initialDraft: undefined,
          uploadFailure: {
            fileId: failedFile === undefined ? undefined : pendingFileIdOf(failedFile),
            message: cancelled ? UPLOAD_CANCELLED_MESSAGE : message,
            stableId,
            retry: () => {
              if (settled) return;
              settled = true;
              setterFor(parkedIn)((s) => ({
                failedUploads: s.failedUploads.filter((p) => p.tempId !== tempId),
              }));
              void get().send(text, agentId, files, {
                stableId,
                replyDraft: opts?.replyDraft,
                pinnedConversationId: parkedIn,
                retryOfParkedUpload: true,
                inheritedUploads: ownedUploads,
              });
            },
            remove: () => {
              if (settled) return;
              settled = true;
              setterFor(parkedIn)((s) => ({
                failedUploads: s.failedUploads.filter((p) => p.tempId !== tempId),
              }));
              forgetUnsentSend(parkedIn, stableId);
              // Only uploads this attempt created privately: none is in the shared cache yet.
              for (const { file, block } of ownedUploads) {
                if (uploadedFileBlockCache.get(file)?.get(parkedIn)?.file_id === block.file_id) {
                  uploadedFileBlockCache.get(file)?.delete(parkedIn);
                }
                deleteSessionFile(parkedIn, block.file_id).catch((error: unknown) =>
                  console.warn("Couldn't remove a removed message's upload", error),
                );
              }
            },
          },
        };
      }
      // A private upload that never reaches the POST, and isn't parked, is removed rather than orphaned.
      if (deferPublish && !posting && parked === null && postedSessionId !== null) {
        for (const { block } of uploads.owned) {
          deleteSessionFile(postedSessionId, block.file_id).catch((error: unknown) =>
            console.warn("Couldn't remove an unposted attachment upload", error),
          );
        }
      }
      // Roll back the optimistic bubble — no server idle will fire. A parked send moves to
      // `failedUploads` instead, so the consumed-event FIFO never sees it.
      failSet((s) => ({
        pendingUserMessages: s.pendingUserMessages.filter((p) => p.tempId !== tempId),
        ...(parked !== null ? { failedUploads: [...s.failedUploads, parked] } : {}),
      }));
      // A delivered send needs no card. One the server never answered may still
      // arrive, so its card names the send for the commit that retracts it. A cancel
      // or a parked upload already says what happened, so it adds none.
      const sentText = failGet().isNativeTerminalSession ? messageContentText(content) : "";
      const failureCard: ErrorBlock | null =
        deliveredDespiteFailure || parked !== null
          ? null
          : {
              ...makeClientErrorBlock(message, code),
              // Throttling leaves the session healthy: a notice, so its row shows no error.
              ...(throttled ? { level: "info" as const, title: message } : {}),
              ...(serverRefused
                ? {}
                : { unansweredSend: { stableId, ...(sentText ? { text: sentText } : {}) } }),
            };
      if (!alreadyStreaming) {
        if (failGet().activeResponse !== null) {
          // A response bubble already exists (the turn started, then failed)
          // — mark it failed so the error rides on that bubble.
          finalizeActive(failSet, "failed", message, null);
        } else if (!callerHandlesError && failureCard !== null) {
          // No response bubble to carry the failure — the turn never started
          // (e.g. the runner never came online, so POST /events 503'd). Append
          // a standalone error block so the user sees WHY nothing happened
          // instead of being left on a silent, empty composer. Skipped when the
          // caller owns the error UX (it surfaces the failure elsewhere).
          failSet((s) => ({ blocks: [...s.blocks, failureCard] }));
        }
        // A message a rate limit put back in the queue changed nothing on the server. It waits
        // only behind a turn this session's stream reported, not a "running" replayed at open.
        const requeued = rateLimitedHere || waitsBehindHold || budgetSpent;
        failSet((s) => ({
          status: "idle",
          ...(requeued
            ? s.sessionStatus === "running" && !s.streamShowsRunning
              ? { sessionStatus: "idle" as const }
              : {}
            : {
                sessionStatus: "idle" as const,
                backgroundTaskCount: 0,
                backgroundTasks: [],
                backgroundAgents: [],
              }),
        }));
      } else {
        // Sent alongside an already-streaming turn (or a stranded latch): the
        // bubble is rolled back above, so without a block the message vanishes
        // with no trace — the failure mode that makes this class of bug so hard
        // to see. Surface it WITHOUT touching the turn lifecycle: finalizeActive
        // would fail a live response, and settling status would end a turn that
        // is still running. Skipped when the caller owns the error UX.
        if (!callerHandlesError && failureCard !== null) {
          failSet((s) => ({ blocks: [...s.blocks, failureCard] }));
        }
      }
    } finally {
      endProgress();
      inFlightSends.delete(stableId);
      if (postedSessionId !== null && !keepUnsentRecord)
        forgetUnsentSend(postedSessionId, stableId);
      // Release the next queued send regardless of success/failure so one
      // failed POST can't stall the chain forever.
      releaseSend();
    }
  },

  sendSlashCommand: async (name, args, agentId, opts) => {
    if (!agentId) {
      throw new Error("chatStore.sendSlashCommand: no agentId");
    }
    // See `send`: an explicit pin (navigate-first background dispatch) targets
    // the just-created session even after the user moved to another chat.
    const pinnedId = opts?.pinnedConversationId ?? null;
    const pinnedSetter: typeof setActive = pinnedId === null ? setActive : setterFor(pinnedId);
    // Mirror `send`'s lifecycle scaffolding (streaming flag + send-chain
    // serialization) so a skill invocation behaves like any other turn.
    const alreadyStreaming =
      pinnedId === null
        ? get().status === "streaming"
        : setterForState(pinnedId)?.status === "streaming";
    if (!alreadyStreaming) {
      // See `send`: latch and status on one entry, in one patch.
      pinnedSetter({
        status: "streaming",
        activeResponse: null,
        sendLatchedAt: Date.now(),
        sendLatchSeenRunning: null,
      });
    }
    // Optimistic echo of the typed command, mirroring `send`. Without it
    // the chat shows nothing until the server's `slash_command` receipt
    // arrives over SSE — and on a fresh session that POST is held open
    // while the host boots a runner and resolves the skill, so a
    // skill-first session flashed the empty-chat state for seconds. The
    // pump's `slash_command` case pops this FIFO entry the moment the
    // receipt (and its synthesized `${id}:user` echo block) lands, so the
    // optimistic bubble swaps for the committed one in the same flush.
    pendingSeq += 1;
    const tempId = `pend_${pendingSeq}`;
    const commandText = args ? `/${name} ${args}` : `/${name}`;
    const selfAuthor = getCurrentAuthorId();
    pinnedSetter((s) => ({
      pendingUserMessages: [
        ...s.pendingUserMessages,
        {
          tempId,
          content: [{ type: "input_text" as const, text: commandText }],
          createdAtS: Math.floor(Date.now() / 1000),
          ...(selfAuthor !== null ? { author: selfAuthor } : {}),
        },
      ],
    }));

    // Pin the destination at submit time — see `send` above for why a late
    // resolve mis-routes to the session the user has since switched to.
    const submitConversationId = pinnedId ?? get().conversationId;
    const endPlanStop = supersedePlanStop(submitConversationId);

    const { waitForPrior, rekey, releaseSend } = enterSendChain(submitConversationId);

    // The session this command actually posts to, once resolved.
    let postedSessionId: string | null = null;

    try {
      await waitForPrior();
      // See `send`: rekey inside the call, before the new id is visible.
      const sessionId = await ensureBoundSession(agentId, get, opts, submitConversationId, rekey);
      postedSessionId = sessionId;
      // Same wire shape the REPL sends (repl/_repl.py). The server resolves
      // the skill, persists a visible receipt + hidden `<skill>` meta
      // message, and forwards the meta to the runner.
      const postResult = await withStillSendingMark(sessionId, tempId, () =>
        postEvent(sessionId, {
          type: "slash_command",
          data: {
            kind: "skill",
            name,
            arguments: args,
            ...(setterForState(sessionId)?.startupPending
              ? { stable_id: randomUUID().replace(/-/g, "") }
              : {}),
          },
        }),
      );
      if (postResult.denied) {
        // Denied commands publish no receipt, so nothing will pop the
        // optimistic echo — roll it back here alongside the status settle.
        // Targets the session the command posted to: a backgrounded
        // conversation must still roll its echo back, and settling the VISIBLE
        // one would clobber an unrelated chat.
        setterFor(sessionId)((s) => {
          const patch: Partial<ChatState> = {
            pendingUserMessages: s.pendingUserMessages.filter((p) => p.tempId !== tempId),
          };
          if (!alreadyStreaming) {
            patch.status = "idle";
            patch.sessionStatus = "idle";
            patch.backgroundTaskCount = 0;
            patch.backgroundTasks = [];
            patch.backgroundAgents = [];
          }
          return patch;
        });
      } else {
        endPlanStop();
        // POST accepted: the server persisted the visible receipt, so
        // navigation can rely on the snapshot — mark the echo settled
        // and drop any stash copy. Without this, an echo stashed by a
        // mid-POST navigate-away strands forever: the receipt is a
        // SlashCommandBlock, not a user message, so the navigate-back
        // text dedupe can never match it, and no consumed event fires.
        setterFor(sessionId)((s) => ({
          pendingUserMessages: s.pendingUserMessages.map((p) =>
            p.tempId === tempId ? { ...p, posted: true } : p,
          ),
        }));
      }
      queryClient?.invalidateQueries({ queryKey: ["conversations"] });
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      // Settle the conversation this command targeted, wherever the user is
      // now: its echo must roll back and its status must not stay "streaming"
      // forever. Target `postedSessionId ?? submitConversationId` (mirrors
      // `send`'s catch): a bind failure throws before `postedSessionId` is set,
      // but the pin/submit id already names the session, so a failed pinned
      // command settles the real session, not the visible one. Null → active.
      const failTarget = postedSessionId ?? submitConversationId;
      const failSet = failTarget === null ? setActive : setterFor(failTarget);
      // Roll back the optimistic echo — no receipt will reconcile it.
      failSet((s) => ({
        pendingUserMessages: s.pendingUserMessages.filter((p) => p.tempId !== tempId),
      }));
      if (!alreadyStreaming) {
        finalizeActive(failSet, "failed", message, null);
        failSet({ status: "idle" });
      } else {
        // Same as `send`: surface the failure without settling a turn that may
        // still be live, so a failed command can't vanish silently.
        const { code } = describeSendFailure(err);
        failSet((s) => ({ blocks: [...s.blocks, makeClientErrorBlock(message, code)] }));
      }
    } finally {
      releaseSend();
    }
  },

  stop: () => {
    const state = get();
    const sessionId = state.conversationId;
    if (!sessionId) return;
    const initialDraft = state.pendingUserMessages.find((p) => p.initialDraft)?.initialDraft;
    if (initialDraft) {
      const draft = getSessionDraft(sessionId) ?? initialDraft;
      setSessionDraft(sessionId, draft);
      setActive({
        pendingUserMessages: [],
        status: "idle",
        sendLatchedAt: null,
        failedSendDraft: { ...draft, conversationId: sessionId },
      });
      // What was queued behind it must not go first; it waits for an explicit retry.
      suspendQueuedMessages(sessionId);
      // A local follow-up must not prevent Interrupt from stopping earlier work.
      if (
        state.activeResponse?.state !== "streaming" &&
        state.sessionStatus !== "running" &&
        state.sessionStatus !== "waiting" &&
        state.backgroundTaskCount === 0
      )
        return;
    }
    if (isTempConvId(sessionId) || state.stopRequested) return;
    // The agent works on until the server takes the interrupt, so the turn shows as stopping;
    // once taken, the server ends it on the stream, which stays open. The answer lands on
    // this session whether or not it's still on screen.
    const settle: Setter = (patch) =>
      get().conversationId === sessionId ? setActive(patch) : setterFor(sessionId)(patch);
    // The interrupt isn't tied to a turn: a resend after this one ends could stop the next.
    const request = new AbortController();
    // Only a live response names the turn; a finished one left on screen is the last turn's.
    const responseId =
      state.activeResponse?.state === "streaming" ? state.activeResponse.responseId : null;
    pendingInterrupts.set(sessionId, {
      request,
      responseId,
      adoptsTurn:
        responseId === null && (state.status === "streaming" || state.sessionStatus === "running"),
      parked: state.sessionStatus === "waiting",
      stream: state.abortController ?? null,
    });
    const owns = () => pendingInterrupts.get(sessionId)?.request === request;
    settle({ stopRequested: true });
    const taken = () => {
      if (!owns()) return;
      pendingInterrupts.delete(sessionId);
      let stopped = false;
      settle((s) => {
        // The turn ended on its own while the interrupt waited.
        if (!s.stopRequested) return {};
        stopped = true;
        const patch: Partial<ChatState> = {
          pendingUserMessages: [],
          status: "idle",
          sessionStatus: "idle",
          backgroundTaskCount: 0,
          backgroundTasks: [],
          backgroundAgents: [],
          blockedOn: null,
          stopRequested: false,
        };
        if (s.activeResponse?.state === "streaming") {
          patch.activeResponse = { ...s.activeResponse, state: "cancelled", error: null };
        }
        return patch;
      });
      if (!stopped) return;
      // Optimistic: a poll that interleaves before the server's idle edge may
      // briefly revert the sidebar dot. Self-corrects on the real idle event.
      patchConversationStatusInCache(sessionId, "idle");
      // Mirror the session.status handler: a sub-agent's row lives in its parent's
      // child-sessions list, not the sidebar, so refresh the rail in lockstep.
      const snapshot = queryClient?.getQueryData<Session>(["session", sessionId]);
      if (snapshot?.parentSessionId) {
        queryClient?.invalidateQueries({
          queryKey: childSessionsQueryKey(snapshot.parentSessionId),
        });
      }
    };
    const refused = (err: unknown, prior?: RateLimitedRetries) => {
      // Cancelled when its turn ended, or a later stop owns the turn now.
      if (!owns()) return;
      // A rate-limited stop goes again while its turn lasts; the turn ending cancels it.
      const next =
        err instanceof ApiError && err.status === 429 ? rateLimitedRetryAt(err, prior) : null;
      if (next !== null) {
        const resend = setTimeout(
          () => {
            if (!owns()) return;
            // A timer that fired late (a sleeping laptop) doesn't stretch the budget.
            if (rateLimitBudgetSpent(next)) refused(spentRateLimit(), next);
            else attempt(next);
          },
          Math.max(0, next.at - Date.now()),
        );
        request.signal.addEventListener("abort", () => clearTimeout(resend), { once: true });
        return;
      }
      pendingInterrupts.delete(sessionId);
      // The agent is still working: give the turn back, with Interrupt.
      settle({ stopRequested: false });
      if (err instanceof ApiError && err.status === 429) {
        toast.warning(
          "Rate limited: the stop didn't reach the agent, so it's still working. Try again shortly.",
        );
      } else {
        toast.error("The stop didn't reach the agent, so it's still working. Try again.");
      }
    };
    const attempt = (prior?: RateLimitedRetries) => {
      interruptSession(sessionId, undefined, { signal: request.signal }).then(
        taken,
        (err: unknown) => refused(err, prior),
      );
    };
    attempt();
  },

  switchTo: async (conversationId) => {
    if (get().conversationId === conversationId) return;

    // Whether this conversation is already live AND current decides everything
    // below, so read it before anything can create the entry. A retained entry
    // whose stream died (terminal status, failed bind) is deliberately NOT
    // treated as live: it must cold-bind again or it stays stale forever.
    const wasLive = conversationId !== null && isConversationStreamCurrent(conversationId);

    // No abort, no state wipe: the outgoing conversation's entry keeps its
    // stream open and keeps applying events in the background. That is the
    // whole feature — returning to it paints instantly and is already current,
    // instead of paying a reconnect plus a snapshot re-fetch.
    rootSetState({
      conversationId,
      // Clear any pending supersession redirect: we've now switched sessions,
      // so a leftover target (e.g. already consumed by the navigate that
      // brought us here) must not fire again.
      redirectToConversationId: null,
      // Drop any queued "Attach to agent" chip the outgoing composer hadn't
      // drained yet, so it can't bleed into the incoming composer (which drains
      // the store on mount).
      pendingComposerAttachments: [],
    });
    conversationRegistry.setActive(conversationId);

    if (conversationId === null) {
      // Landing route: nothing to project, so reset the mirrored fields to a
      // clean slate rather than leaving the last conversation painted.
      rootSetState(createInitialConversationState() as Parameters<typeof rootSetState>[0]);
      return;
    }

    // A client-only conversation (temp:*) shown while `createSession` is in
    // flight has no server session to bind — its entry holds the optimistic
    // first-message bubble locally. Paint it and return; the background create
    // rekeys it to the real id (which then binds). If the entry is gone (a stale
    // temp URL survived a reload — it can't be re-created), reset to landing
    // state as a backstop; ChatPage redirects the URL to `/` (isStaleTempConvId).
    if (isTempConvId(conversationId)) {
      if (conversationRegistry.peek(conversationId) === undefined) {
        conversationRegistry.setActive(null);
        rootSetState({ conversationId: null } as Parameters<typeof rootSetState>[0]);
        rootSetState(createInitialConversationState() as Parameters<typeof rootSetState>[0]);
        return;
      }
      conversationRegistry.acquire(conversationId);
      mirrorActiveEntry();
      return;
    }

    // Sends the server hasn't acknowledged, carried across the re-bind below.
    let unsentOnRebind: ReturnType<typeof unsentWorkOf> = {
      pendingUserMessages: [],
      failedUploads: [],
    };
    if (!wasLive) {
      // Drop any retained-but-dead entry so `acquire` builds a fresh one. A
      // re-bind has to start from the initial state: `bindStream` PREPENDS its
      // snapshot to whatever `blocks` already holds, so re-binding onto a dead
      // entry's stale transcript would duplicate and mis-order it. Unsent
      // bubbles are the one thing worth keeping — the server can't replay what
      // it was never told about.
      const deadEntry = conversationRegistry.peek(conversationId)?.getState();
      if (deadEntry !== undefined) unsentOnRebind = unsentWorkOf(deadEntry);
      conversationRegistry.release(conversationId);
    }
    const entry = conversationRegistry.acquire(conversationId);
    if (!wasLive) {
      // Cold entry: nothing is hydrated yet, so the page must show the
      // hydrating placeholder rather than mount the composer against empty
      // state. Without this, session-scoped model fields are still null and the
      // composer briefly paints incomplete configuration until the snapshot lands.
      // A live entry deliberately skips this — painting it instantly, with no
      // placeholder, is the whole point of keeping streams open.
      entry.setState({
        loadingConversation: true,
        ...(hasUnsentWorkToCarry(unsentOnRebind) ? unsentOnRebind : {}),
      });
    }
    // Paint whatever the entry already holds. For a live entry that is the
    // current transcript; for a fresh one it is the initial state.
    mirrorActiveEntry();
    if (wasLive) {
      // An open stream is not proof the entry is current: a session stream
      // routed to the wrong replica stays open and heartbeats while delivering
      // no events, and a reconnect loop that never re-opens holds the
      // controller too. Verify the instantly-painted transcript against the
      // committed snapshot in the background; item-id dedupe makes this a
      // no-op when the entry really is current.
      const controller = entry.getState().abortController;
      void reconcileOnReconnect(
        conversationId,
        entrySetter(entry),
        entryGetter(entry),
        controller === null ? undefined : nativePreviewTombstonesByController.get(controller),
      );
      return;
    }

    // Cold entry: bind its stream and hydrate history. `hydratePending` replays
    // the snapshot's un-consumed native messages — correct here because a fresh
    // entry has no live optimistic bubbles to overwrite. This is the only path
    // that loads a session on switch (a live/current one paints instantly and
    // returned above), so time it as the get_session CUJ.
    const getInteraction = startTimedInteraction("get_session", conversationId);
    try {
      await bindStream(conversationId, entrySetter(entry), entryGetter(entry), true);
      // bindStream catches a snapshot failure into `conversationLoadError`
      // instead of throwing, so read it to report the real outcome.
      if (entry.getState().conversationLoadError !== null) getInteraction.fail();
      else getInteraction.complete();
    } catch (error) {
      getInteraction.fail();
      throw error;
    }
  },

  submitApproval: async (elicitationId, action, content, meta, conversationId) => {
    // Operate on the passed conversation (a side-chat child) or the active one.
    // A side-chat pane renders the same approval card but its elicitation lives
    // in the CHILD's entry, so reading/writing the active conversation's blocks
    // would answer the wrong session and leave the child blocked.
    const sessionId = conversationId ?? get().conversationId;
    if (!sessionId) return;
    const scopedState = conversationId ? (setterForState(conversationId) ?? get()) : get();
    const write = setterFor(sessionId);
    const originalBlock = scopedState.blocks.find(
      (b): b is ElicitationBlock => b.type === "elicitation" && b.elicitationId === elicitationId,
    );
    if (
      originalBlock?.nativeDelivery &&
      (originalBlock.status !== "pending" || originalBlock.nativeDelivery.state === "sending")
    )
      return;
    const targetSessionId =
      scopedState.blocks.find(
        (b): b is ElicitationBlock => b.type === "elicitation" && b.elicitationId === elicitationId,
      )?.targetSessionId ?? sessionId;
    // Optimistically flip the matching elicitation block to
    // "responded" so the buttons disappear immediately. No server
    // event confirms the approval — the agent just resumes (or
    // refuses) and emits its next stream events, so this local
    // update is the entire UX of "I clicked accept".
    //
    // ``content`` rides through the response field so multi-choice
    // cards (AskUserQuestion) can render the selected label rather
    // than a generic "Approved" pill.
    const responseValue: ElicitationBlock["response"] = {
      action,
      ...(content === undefined ? {} : { content }),
      ...(meta === undefined ? {} : { _meta: meta }),
    };
    write((s) => ({
      blocks: s.blocks.map((b) =>
        b.type === "elicitation" && b.elicitationId === elicitationId
          ? b.nativeDelivery
            ? {
                ...b,
                nativeDelivery: { ...b.nativeDelivery, state: "sending", action },
                response: responseValue,
                sendFailure: null,
              }
            : { ...b, status: "responded", response: responseValue, sendFailure: null }
          : b,
      ),
    }));
    // Sidebar counts drop now, before the server confirms the verdict.
    const holdToken = beginLocalElicitationResolution(
      elicitationId,
      affectedSessionIds(
        [sessionId, targetSessionId],
        (knownSessionId) =>
          queryClient?.getQueryData<Session>(["session", knownSessionId])?.parentSessionId,
      ),
      { nativeDelivery: Boolean(originalBlock?.nativeDelivery) },
    );
    // Human-in-the-loop decision: accept = granted, decline = rejected, cancel =
    // dismissed without deciding. Fires on the user's action (live only).
    emitInteractionPhase({
      interactionId: elicitationId,
      interactionKind: "approval",
      phase: "complete",
      status: action === "accept" ? "success" : action === "decline" ? "failure" : "cancelled",
    });
    elicitationVerdictsInFlight.add(elicitationId);
    bumpElicitationVerdictRevision(sessionId, elicitationId);
    try {
      await approveElicitation(targetSessionId, elicitationId, {
        action,
        ...(content === undefined ? {} : { content }),
        ...(meta === undefined ? {} : { _meta: meta }),
      });
      acknowledgeLocalElicitationResolution(elicitationId, holdToken);
      clearAskUserQuestionDraft(elicitationId);
      if (elicitationRechecksAfterVerdict.delete(elicitationId)) {
        void recheckAnsweredElicitation(sessionId, elicitationId);
      }
    } catch (error) {
      cancelLocalElicitationResolution(elicitationId, holdToken);
      // Back to pending with the verdict kept, so the card can say it wasn't sent and offer Retry.
      //
      // Targets the conversation whose card this is: the approval POST can
      // outlive a switch away, and rolling back the VISIBLE conversation would
      // reopen an unrelated chat's card while leaving this one wrongly
      // answered.
      const sendFailure: ApprovalSendFailure = {
        reason: approvalSendFailureReason(error),
        action,
        ...(content === undefined ? {} : { content }),
        ...(meta === undefined ? {} : { meta }),
      };
      write((s) => ({
        blocks: s.blocks.map((b) =>
          b.type === "elicitation" &&
          b.elicitationId === elicitationId &&
          b.response === responseValue
            ? {
                ...b,
                status: "pending",
                response: null,
                sendFailure,
                ...(b.nativeDelivery ? { nativeDelivery: originalBlock?.nativeDelivery } : {}),
              }
            : b,
        ),
      }));
    } finally {
      elicitationVerdictsInFlight.delete(elicitationId);
      elicitationRechecksAfterVerdict.delete(elicitationId);
    }
  },

  flashUserMessage: (itemId) => {
    if (flashTimer !== null) clearTimeout(flashTimer);
    setActive({ flashItemId: itemId });
    flashTimer = setTimeout(() => {
      flashTimer = null;
      setActive({ flashItemId: null });
    }, FLASH_DURATION_MS);
  },

  addComposerAttachment: (attachment) => {
    setActive((s) => {
      const k = composerAttachmentKey(attachment);
      if (s.pendingComposerAttachments.some((a) => composerAttachmentKey(a) === k)) return s;
      return { pendingComposerAttachments: [...s.pendingComposerAttachments, attachment] };
    });
  },

  clearPendingComposerAttachments: () => setActive({ pendingComposerAttachments: [] }),

  dismissStreamBudgetBanner: () => rootSetState({ streamBudgetBannerDismissed: true }),

  dismissSandboxAction: (details) => setActive({ sandboxActionDismissed: details }),

  dismissBtwSidechat: () => {
    const { conversationId } = get();
    setActive({ btwSidechat: null });
    // Mirror the close to the terminal so its own /btw overlay (a separate
    // surface) shuts in lockstep. Best-effort and fire-and-forget: the pane
    // overlay also auto-dismisses on the next injected message, so a failed
    // or no-op forward changes nothing the user sees.
    if (conversationId) {
      void postEvent(conversationId, { type: "external_btw_dismiss", data: {} }).catch(() => {});
    }
  },

  markRunnerLaunched: (sessionId) =>
    (sessionId === undefined ? setActive : setterFor(sessionId))({ runnerLaunchedAt: Date.now() }),

  compact: async () => {
    const { conversationId } = get();
    if (!conversationId) return;
    // A control event names no turn: replayed after a rate limit, it could act on newer work.
    await postEvent(conversationId, { type: "compact", data: {} }, { retryRateLimited: false });
  },
  clearContext: async () => {
    const { conversationId } = get();
    if (!conversationId) return;
    // Replayed after a rate limit, a clear could wipe context the user has added since.
    const { sessionId } = await postEvent(
      conversationId,
      { type: "clear", data: {} },
      { retryRateLimited: false },
    );
    // A claude-sdk clear names its new session; follow it if the live
    // `session.superseded` redirect was missed, unless the user moved on or a
    // redirect is already pending. A native clear names none.
    if (!sessionId || sessionId === conversationId) return;
    const { conversationId: viewed, redirectToConversationId: pending } = get();
    const followsHere = viewed === conversationId && pending === null;
    useChatStore.setState((s) =>
      s.conversationId === conversationId && s.redirectToConversationId === null
        ? { redirectToConversationId: sessionId }
        : {},
    );
    // The live redirect, which reports a stopped loop, was missed.
    if (followsHere) reportLoopStoppedBySupersession(conversationId);
  },

  rewindToPrompt: async (itemId) => {
    const { conversationId } = get();
    if (!conversationId) return;
    const rewound = await rewindSession(conversationId, itemId);
    if (rewound.attachmentsIncomplete) {
      toast.warning("Some attachments couldn't be restored. Attach them again before sending.");
    }
    const target = rewound.sessionId;
    // A draft the user has edited, cleared or sent in the new session since
    // it opened, here or offscreen, wins over the prompt.
    const untouched = !sessionDraftWasWritten(target);
    const text: SessionDraft = { text: rewound.prompt, files: [] };
    if (untouched) setSessionDraft(target, text);
    const { conversationId: viewed, redirectToConversationId: pending } = get();
    const followsHere = viewed === conversationId && pending !== target;
    useChatStore.setState((s) => ({
      ...(untouched ? { rewindPrefill: { ...text, conversationId: target } } : {}),
      ...(s.conversationId === conversationId ? { redirectToConversationId: target } : {}),
    }));
    // The live redirect, which reports a stopped loop, has not arrived first.
    if (followsHere) reportLoopStoppedBySupersession(conversationId);
    if (!untouched || rewound.attachments.length === 0) return;
    // The text is in; the attachments follow once they download, unless the
    // draft has changed since.
    const revision = sessionDraftRevision(target);
    const files = await rewindAttachmentFiles(target, rewound.attachments);
    if (files.length === 0 || sessionDraftRevision(target) !== revision) return;
    const draft: SessionDraft = { ...text, files };
    setSessionDraft(target, draft);
    useChatStore.setState({ rewindPrefill: { ...draft, conversationId: target } });
  },

  refreshSessionState: async (conversationId) => {
    const id = conversationId ?? get().conversationId;
    if (!id) return;
    await refetchRunnerBackedSessionState(id, {
      refreshState: true,
      applyBindingPatch: true,
    });
  },

  setEffort: async (effort, sessionId) => {
    const target = sessionId === undefined ? get() : setterForState(sessionId);
    if (target === null) return;
    const conversationId = sessionId ?? target.conversationId;
    const previous = target.sessionReasoningEffort;
    (sessionId === undefined ? setActive : setterFor(sessionId))({
      sessionReasoningEffort: effort,
    });
    if (conversationId) {
      if (queryClient === null) {
        throw new Error("chatStore.setEffort: queryClient not initialized");
      }
      const pick = trackLiveSettingPick(conversationId, "reasoningEffort", previous);
      try {
        const session = await queryClient.fetchQuery({
          queryKey: ["session", conversationId],
          queryFn: () => getSessionSlim(conversationId),
          staleTime: Infinity,
          retry: false,
        });
        // Harness has no effort control: undo the optimistic session-scoped write
        // so this conversation doesn't claim an effort the server will never hold.
        // SDK harnesses carry no wrapper label, so resolve their declared effort
        // family to recognize that they do take a ``reasoning_effort`` override.
        if (!supportsEffortControl(session, await effortFamilyForSession(session))) {
          setterFor(conversationId)({ sessionReasoningEffort: null });
          return;
        }
        await updateSession(conversationId, { reasoningEffort: effort });
        pick.confirm(effort);
      } catch (err) {
        // Adopt the server's settled effort, not an earlier unconfirmed pick; keep a newer pick.
        // A newer write that replaced this one while it waited out a rate limit may have come
        // from outside the store, so this runs then too.
        const settled = await settledSessionSetting(conversationId, "reasoningEffort", pick);
        setterFor(conversationId)((s) =>
          s.sessionReasoningEffort === effort ? { sessionReasoningEffort: settled } : {},
        );
        if (isSupersededWrite(err)) return;
        throw err;
      } finally {
        pick.done();
      }
    }
  },

  setModel: async (model, opts) => {
    const sessionId = opts?.sessionId;
    const target = sessionId === undefined ? get() : setterForState(sessionId);
    if (target === null) return false;
    const conversationId = sessionId ?? target.conversationId;
    const previous = target.sessionModelOverride;
    (sessionId === undefined ? setActive : setterFor(sessionId))({ sessionModelOverride: model });
    if (conversationId) {
      const expectConfirmation = opts?.expectConfirmation === true && model !== null;
      if (expectConfirmation) {
        // Reported-model sessions: the chip keeps the harness's model until
        // its own report confirms the switch. Mark the ask pending BEFORE
        // the PATCH: the PATCH is held open while the runner drives and
        // CONFIRMS the switch, so the harness's `session.model` report
        // usually arrives before the PATCH resolves — pending set after the
        // response would miss that clear and strand the spinner. The
        // `session.model` event or a `model_change_not_applied` error
        // settles it; the timer is spinner hygiene for the case where
        // neither ever arrives (e.g. the session fell asleep mid-ask) — it
        // outlasts the server's 20 s runner-forward budget.
        setterFor(conversationId)({ pendingModelChange: model });
        setTimeout(() => {
          setterFor(conversationId)((s) =>
            s.pendingModelChange === model ? { pendingModelChange: null } : {},
          );
        }, 30_000);
      }
      const pick = trackLiveSettingPick(conversationId, "modelOverride", previous);
      let session;
      try {
        session = await updateSession(conversationId, { modelOverride: model });
        pick.confirm(session.modelOverride ?? null);
      } catch (err) {
        // Nothing will confirm a refused ask; adopt the server's settled model unless a newer
        // pick replaced it. A newer write that replaced this one while it waited out a rate
        // limit may have come from outside the store (a host switch clears the model), so
        // this runs then too.
        const settled = await settledSessionSetting(conversationId, "modelOverride", pick);
        setterFor(conversationId)((s) => ({
          ...(expectConfirmation && s.pendingModelChange === model
            ? { pendingModelChange: null }
            : {}),
          ...(s.sessionModelOverride === model ? { sessionModelOverride: settled } : {}),
        }));
        if (isSupersededWrite(err)) return false;
        throw err;
      } finally {
        pick.done();
      }
      // Server-canonical may differ from the optimistic write (e.g.
      // when a clear alias was sent) — refresh local state to match.
      const canonical = session.modelOverride ?? null;
      // The override belongs to the session that was PATCHed, so apply it there
      // even if the user has since switched away.
      setterFor(conversationId)({ sessionModelOverride: canonical });
    }
    return true;
  },

  setCostControlMode: async (mode, sessionId) => {
    const target = sessionId === undefined ? get() : setterForState(sessionId);
    const conversationId = sessionId ?? target?.conversationId;
    if (!target || !conversationId) return;
    const previous = target.costControlModeOverride;
    // Routing and a pinned model are mutually exclusive: the server's routing
    // guard skips whenever model_override is set, so turning routing ON must
    // also clear this session's pinned model (in the SAME PATCH) — otherwise
    // the old pick (e.g. Opus from the new-chat picker) would win and the judge
    // would never run. Mirrors the new-chat dialog's mutual exclusion. Only
    // clear when a model is actually pinned, so toggling routing on a
    // model-less (e.g. SDK) session doesn't emit a spurious model-cleared change.
    const previousModel = target.sessionModelOverride;
    const clearModel = mode === "on" && previousModel != null;
    // Pin the target: these are this conversation's switches, and the PATCH can
    // outlive a switch away. Resolving the target afterwards would leave a
    // backgrounded conversation showing an optimistic value the server rejected,
    // with no re-bind on return to correct it.
    const patchSet = setterFor(conversationId);
    // Optimistic flip so the pill responds instantly; the PATCH
    // response (or the rollback below) is the settled truth.
    patchSet({
      costControlModeOverride: mode,
      ...(clearModel ? { sessionModelOverride: null } : {}),
    });
    try {
      const session = await updateSession(conversationId, {
        costControlModeOverride: mode,
        ...(clearModel ? { modelOverride: null } : {}),
      });
      patchSet({
        costControlModeOverride: session.costControlModeOverride ?? null,
        ...(clearModel ? { sessionModelOverride: session.modelOverride ?? null } : {}),
      });
    } catch (err) {
      // The server holds whatever landed: this change (a retry in flight can land after a
      // newer write replaced it), a newer write, or neither. Show its routing, and the model
      // this one cleared, wherever this one's pick is still on screen; a newer pick keeps its
      // own. Without the server's values, assume this one didn't land.
      const settled = await serverSettingAfter(conversationId, (session) => session, null);
      patchSet((s) => ({
        ...(s.costControlModeOverride === mode
          ? {
              costControlModeOverride: settled
                ? (settled.costControlModeOverride ?? null)
                : previous,
            }
          : {}),
        ...(clearModel && s.sessionModelOverride === null
          ? { sessionModelOverride: settled ? (settled.modelOverride ?? null) : previousModel }
          : {}),
      }));
      if (isSupersededWrite(err)) return;
      throw err;
    }
  },

  setSubagentRouting: async (mode) => {
    const { conversationId } = get();
    if (!conversationId) return;
    const previous = get().subagentRoutingOverride;
    // Optimistic write so the select responds instantly; the PATCH response
    // (or the rollback below) is the settled truth. Unlike the session's own
    // routing switch this never touches `model_override` — it governs the
    // sub-agents' models, not this session's.
    // Pinned for the same reason as `setCostControlMode` — see there.
    const patchSet = setterFor(conversationId);
    patchSet({ subagentRoutingOverride: mode });
    try {
      const session = await updateSession(conversationId, { subagentRoutingOverride: mode });
      patchSet({ subagentRoutingOverride: session.subagentRoutingOverride ?? null });
    } catch (err) {
      // Show what the server holds, not an earlier pick that may never have landed, unless a
      // newer pick is on screen. A newer write that replaced this one may also have come from
      // elsewhere.
      const settled = await serverSettingAfter(
        conversationId,
        (session) => session.subagentRoutingOverride ?? null,
        previous,
      );
      patchSet((s) =>
        s.subagentRoutingOverride === mode ? { subagentRoutingOverride: settled } : {},
      );
      if (isSupersededWrite(err)) return;
      throw err;
    }
  },

  refreshSessionOverrides: async () => {
    const { conversationId } = get();
    if (!conversationId) return;
    let session: Session;
    try {
      // Deliberately NOT through `queryClient` — the two switches this reads
      // are plain DB columns, but writing the reply into the shared
      // ``["session", id]`` cache would replace the refreshed snapshot every
      // other surface reads with one the server did not refresh, dropping the
      // runner-backed `model_options` the model picker renders from.
      session = await getSessionSlim(conversationId);
    } catch {
      // Transient (server/runner blip) — keep what we have rather than
      // resetting the switches to their defaults.
      return;
    }
    if (get().conversationId !== conversationId) return;
    setActive({
      costControlModeOverride: session.costControlModeOverride ?? null,
      subagentRoutingOverride: session.subagentRoutingOverride ?? null,
    });
  },

  setCodexPlanMode: async (enabled) => {
    const { conversationId } = get();
    if (!conversationId) return;
    const previous = get().codexPlanMode;
    // Pinned for the same reason as `setCostControlMode` — see there.
    const patchSet = setterFor(conversationId);
    patchSet({ codexPlanMode: enabled });
    try {
      const session = await updateSession(conversationId, { codexPlanMode: enabled });
      patchSet({ codexPlanMode: codexPlanModeFromSession(session) });
    } catch (err) {
      // Show what the server holds, not an earlier pick that may never have landed, unless a
      // newer pick is on screen. A newer write that replaced this one may also have come from
      // elsewhere.
      const settled = await serverSettingAfter(
        conversationId,
        (session) => codexPlanModeFromSession(session),
        previous,
      );
      patchSet((s) => (s.codexPlanMode === enabled ? { codexPlanMode: settled } : {}));
      if (isSupersededWrite(err)) return;
      throw err;
    }
  },

  setClaudePermissionMode: async (mode, sessionId) => {
    const conversationId = sessionId ?? get().conversationId;
    if (!conversationId) return;
    const previous = (sessionId ? setterForState(sessionId) : get())?.claudePermissionMode ?? "";
    // Pinned for the same reason as `setCostControlMode` — see there.
    const patchSet = setterFor(conversationId);
    // Optimistic, then reconciled against the mode the server confirms the
    // pane landed on — which may differ from what was asked.
    patchSet({ claudePermissionMode: mode });
    try {
      const session = await updateSession(conversationId, { claudePermissionMode: mode });
      patchSet({ claudePermissionMode: claudePermissionModeFromSession(session) ?? "" });
    } catch (err) {
      // Show what the server holds, not an earlier pick that may never have landed, unless a
      // newer pick is on screen. A newer write that replaced this one may also have come from
      // elsewhere.
      const settled = await serverSettingAfter(
        conversationId,
        (session) => claudePermissionModeFromSession(session) ?? "",
        previous,
      );
      patchSet((s) => (s.claudePermissionMode === mode ? { claudePermissionMode: settled } : {}));
      if (isSupersededWrite(err)) return;
      throw err;
    }
  },

  setCodexApprovalMode: async (mode, sessionId) => {
    const conversationId = sessionId ?? get().conversationId;
    if (!conversationId) return;
    const previous = (sessionId ? setterForState(sessionId) : get())?.codexApprovalMode ?? "";
    // Pinned for the same reason as `setCostControlMode` — see there.
    const patchSet = setterFor(conversationId);
    // Optimistic, then reconciled against the mode the server confirms the
    // Codex thread landed on.
    patchSet({ codexApprovalMode: mode });
    try {
      const session = await updateSession(conversationId, { codexApprovalMode: mode });
      patchSet({ codexApprovalMode: codexApprovalModeFromSession(session) ?? "" });
    } catch (err) {
      // Show what the server holds, not an earlier pick that may never have landed, unless a
      // newer pick is on screen. A newer write that replaced this one may also have come from
      // elsewhere.
      const settled = await serverSettingAfter(
        conversationId,
        (session) => codexApprovalModeFromSession(session) ?? "",
        previous,
      );
      patchSet((s) => (s.codexApprovalMode === mode ? { codexApprovalMode: settled } : {}));
      if (isSupersededWrite(err)) return;
      throw err;
    }
  },

  loadMoreHistory: async (sessionId) => {
    const conversationId = sessionId ?? get().conversationId;
    const conversation = sessionId ? conversationRegistry.peek(sessionId)?.getState() : get();
    if (!conversation) return;
    const { oldestItemId, loadingMoreHistory, hasMoreHistory, historyGeneration } = conversation;
    if (!conversationId || !oldestItemId || loadingMoreHistory || !hasMoreHistory) return;
    // Pin the originating conversation: this page belongs to it, and it may be
    // backgrounded before the fetch lands. Resolving the target afterwards would
    // strand `loadingMoreHistory: true` on it — and since a live entry is never
    // re-bound on return, that guard would then no-op every future scroll-up.
    const pageSet = setterFor(conversationId);
    pageSet({ loadingMoreHistory: true });
    // Drop the result if the window was reset while this page was in flight
    // (navigate away-and-back, rebind hydration, reconnect re-hydrate): the
    // page is cursor-relative to the OLD window, and prepending it into the
    // new one would invert order or rewind the cursor past a silent gap.
    //
    // Backgrounding is NOT staleness — only disposal (the entry is gone, so
    // nothing to fix) or a generation bump (the window moved under us).
    const stale = (): boolean =>
      isConversationDisposed(conversationId) ||
      (setterForState(conversationId)?.historyGeneration ?? historyGeneration) !==
        historyGeneration;
    try {
      const { items, hasMore } = await fetchSessionItemsPage(conversationId, {
        olderThan: oldestItemId,
        limit: OLDER_HISTORY_PAGE_ITEMS,
      });
      if (stale()) return;
      const newBlocks = itemsToBlocks(items);
      pageSet((state) => {
        // Rebind hydration resets the cursor to the fresh window's top while
        // keeping scrolled-up blocks, so an older page can overlap — dedupe.
        const seen = new Set(
          state.blocks.map((b) => b.ctx.itemId).filter((iid): iid is string => Boolean(iid)),
        );
        const unique = newBlocks.filter((b) => !b.ctx.itemId || !seen.has(b.ctx.itemId));
        return {
          blocks: [...unique, ...state.blocks],
          loadedItemIds: mergeLoadedItemIds(
            state.loadedItemIds,
            items.map((item) => item.id),
            "older",
          ),
          hasMoreHistory: hasMore,
          oldestItemId: items[0]?.id ?? state.oldestItemId,
          loadingMoreHistory: false,
        };
      });
    } catch {
      // A stale failure must not disable scroll-up on the NEW window.
      if (stale()) return;
      // A `stale_cursor` 400 lands here too: the oldest loaded item was
      // deleted, so this window's back-cursor is unrecoverable without
      // re-hydrating. Stopping scroll-up matches the pre-existing behaviour
      // for any page failure; a reconnect or revisit rebuilds the window.
      // Disable further fetches on error — a persistent server failure
      // would otherwise re-trigger the scroll listener on every scroll event.
      pageSet({ loadingMoreHistory: false, hasMoreHistory: false });
    }
  },
}));

// ── Store-action setter ──────────────────────────────────
//
// The store's own actions (`send`, `stop`, the picker setters, `loadMoreHistory`)
// write a mix of conversation-scoped and app-global state, and they all mean
// "the conversation on screen". Route their patches so conversation keys reach
// that conversation's entry — which is where the state actually lives — and
// app-global keys stay on the root store.
//
// Declared after the store because it closes over `useChatStore`; hoisting makes
// it available to the actions above, which only ever run after module init.
// zustand's own `set` (`_rootSet`) is unused: it writes the root store, which is
// a projection of the active entry, so a write there would be overwritten by the
// next mirror.
function setActive(partial: Partial<ChatState> | ((state: ChatState) => Partial<ChatState>)): void {
  const active = conversationRegistry.getActive();
  if (active === null) {
    // Landing route (`/`): no entry exists yet because the session hasn't been
    // created. Buffer conversation-scoped writes on the root store so the
    // landing composer's optimistic bubble renders immediately; `switchTo` /
    // `ensureBoundSession` adopt them into the new entry once it exists (see
    // `adoptPreSessionState`). Dropping them here would make the first message
    // of a new chat vanish until the server echoed it back.
    rootSetState(partial as Parameters<typeof rootSetState>[0]);
    return;
  }
  entrySetter(active)(partial);
}

// ── Internal helpers ─────────────────────────────────────

// Merge chronological id windows. Ids past the last one they share keep the incoming window's
// side: an older page goes before what was held, a newer reconnect page after it.
function mergeLoadedItemIds(
  existing: string[],
  incoming: string[],
  incomingAge: "older" | "newer",
): string[] {
  const positions = new Map(existing.map((id, index) => [id, index]));
  const merged: string[] = [];
  let existingStart = 0;
  let incomingStart = 0;
  for (const [index, id] of incoming.entries()) {
    const position = positions.get(id);
    if (position === undefined || position < existingStart) continue;
    for (; existingStart < position; existingStart += 1) merged.push(existing[existingStart]!);
    for (; incomingStart < index; incomingStart += 1) merged.push(incoming[incomingStart]!);
    merged.push(id);
    existingStart = position + 1;
    incomingStart = index + 1;
  }
  const heldRest = existing.slice(existingStart);
  const incomingRest = incoming.slice(incomingStart);
  merged.push(
    ...(incomingAge === "newer" ? [...heldRest, ...incomingRest] : [...incomingRest, ...heldRest]),
  );
  return [...new Set(merged)];
}

export function isCompactControl(
  harness: string | null | undefined,
  text: string,
  files?: File[],
): boolean {
  return (
    (harness === "codex-native" || harness === "claude-sdk" || harness === "pi-native") &&
    !files?.length &&
    text.trim() === "/compact"
  );
}

export function rejectBusyCompact(conversationId: string | null): boolean {
  const state = conversationId === null ? undefined : setterForState(conversationId);
  if (state?.sessionHarness === "claude-sdk" || state?.sessionHarness === "pi-native") return false;
  if (state?.status !== "streaming" && state?.sessionStatus !== "running") return false;
  toast.error("Compact is disabled while a chat is in progress", { richColors: true });
  return true;
}

/** Whether a conversation has a message waiting for its offline host; none of its queue sends early. */
function waitsForHost(queuedMessages: QueuedMessage[], conversationId: string | null): boolean {
  return queuedMessages.some((m) => m.conversationId === conversationId && m.waitingForHost);
}

/**
 * Whether the conversation's queue still holds a message a rate limit refused (waiting
 * out its wait, about to resend, or waiting for the user's Retry): a send waiting its
 * turn must not overtake it. A send refused before (`order`) yields only to messages
 * refused before it.
 */
function rateLimitHoldsQueue(
  queuedMessages: QueuedMessage[],
  conversationId: string | null,
  order?: number,
): boolean {
  return queuedMessages.some(
    (m) =>
      m.conversationId === conversationId &&
      isRateLimitRefused(m) &&
      (order === undefined || m.rateLimit!.order < order),
  );
}

/**
 * Whether a rate limit refused this message itself (it waits to go again, or for Retry),
 * not only held it behind one that was.
 */
export function isRateLimitRefused(message: QueuedMessage): boolean {
  return (
    message.rateLimit !== undefined &&
    (message.rateLimit.retries > 0 || message.requiresRetry === true)
  );
}

/**
 * Whether a queued message is a send a rate limit is holding: refused itself, or waiting
 * behind a refused one sent before it. It shows in the transcript, not the composer's queue.
 */
export function isRateLimitHeld(message: QueuedMessage, queue: QueuedMessage[]): boolean {
  const order = message.rateLimit?.order;
  if (order === undefined) return false;
  if (isRateLimitRefused(message)) return true;
  return queue.some(
    (m) =>
      m !== message &&
      m.conversationId === message.conversationId &&
      isRateLimitRefused(m) &&
      m.rateLimit!.order < order,
  );
}

/** Messages in send order: those a rate limit refused first, by refusal, then the rest as queued. */
function inRefusalOrder(messages: QueuedMessage[]): QueuedMessage[] {
  const refusalOrder = (m: QueuedMessage) => m.rateLimit?.order ?? Number.POSITIVE_INFINITY;
  return messages
    .map((m, index) => ({ m, index }))
    .sort((a, b) => refusalOrder(a.m) - refusalOrder(b.m) || a.index - b.index)
    .map(({ m }) => m);
}

/** Whether a message is still waiting out a rate limit; a passed deadline holds nothing. */
function waitsOutRateLimit(message: QueuedMessage, now: number = Date.now()): boolean {
  const resendAt = message.rateLimit?.resendAt ?? null;
  return resendAt !== null && resendAt > now;
}

/** Whether a conversation's queue is held: for its offline host, or out a rate limit's wait. */
function holdsQueue(queuedMessages: QueuedMessage[], conversationId: string | null): boolean {
  return queuedMessages.some(
    (m) =>
      m.conversationId === conversationId && (m.waitingForHost === true || waitsOutRateLimit(m)),
  );
}

/** The conversation's queued message that sends as soon as its session is free, if any. */
export function sendableQueuedHead(
  queuedMessages: QueuedMessage[],
  conversationId: string | null | undefined,
): QueuedMessage | null {
  const head = queuedMessages.find((m) => m.conversationId === conversationId);
  if (head === undefined || head.requiresRetry) return null;
  return holdsQueue(queuedMessages, head.conversationId) ? null : head;
}

/** Await a send's POST, marking its pending bubble once the POST is slow to answer. */
async function withStillSendingMark<T>(
  sessionId: string,
  tempId: string,
  post: () => Promise<T>,
): Promise<T> {
  const timer = setTimeout(() => {
    setterFor(sessionId)((s) => ({
      pendingUserMessages: s.pendingUserMessages.map((p) =>
        p.tempId === tempId && p.posted !== true ? { ...p, stillSending: true } : p,
      ),
    }));
  }, SEND_STILL_SENDING_AFTER_MS);
  try {
    // Never cancelled: the server may already have accepted the send.
    return await post();
  } finally {
    clearTimeout(timer);
  }
}

const HOST_HOLD_NOTICE_TITLE = "Waiting for host";
const SANDBOX_HOLD_NOTICE_TITLE = "Waiting for sandbox";
const SANDBOX_HOLD_NOTICE =
  "The session's sandbox is still starting. Your message will be sent when it is ready.";
// Resend interval: the server already waited minutes on the launch, so a resend should find
// it still in flight or settled.
export const SANDBOX_HOLD_RETRY_MS = 30_000;
const SANDBOX_HOLD_EXPIRED_MESSAGE =
  "The sandbox did not finish starting. Your message was not sent.";

/** Released sandbox sends keep their deadline while a busy session delays dispatch. */
function isSandboxHeldSend(
  message: QueuedMessage,
  conversationId: string,
): message is QueuedMessage & { sandboxStartDeadline: number } {
  return (
    message.conversationId === conversationId &&
    message.sandboxStartDeadline !== undefined &&
    !message.requiresRetry
  );
}

/** A refusal can obsolete a preexisting failure, never one that overtook its response. */
function outdateSandboxFailure(sandboxStatusAtPost: SandboxStatus | null | undefined): void {
  if (sandboxStatusAtPost?.stage === "failed") outdatedSandboxFailures.add(sandboxStatusAtPost);
}

function clearSandboxHoldRetry(conversationId: string): void {
  clearTimeout(sandboxHoldRetryTimers.get(conversationId));
  sandboxHoldRetryTimers.delete(conversationId);
}

/**
 * Resend a conversation's held sends after SANDBOX_HOLD_RETRY_MS even if its host still reads
 * offline: a wake that fails leaves the host offline, so waiting for it alone could hold forever.
 */
function scheduleSandboxHoldRetry(conversationId: string): void {
  clearTimeout(sandboxHoldRetryTimers.get(conversationId));
  const timer = setTimeout(() => {
    sandboxHoldRetryTimers.delete(conversationId);
    const store = useChatStore.getState();
    const waiting = store.queuedMessages.filter((m) => isSandboxHeldSend(m, conversationId));
    if (waiting.length === 0) return;
    store.releaseHostHeldMessages(conversationId);
    if (conversationId === store.conversationId) store.maybeFlushQueuedHead();
    else store.flushBackgroundQueues();
    const now = Date.now();
    // Past the wait, one the flush could not send (the session was busy, say) fails too.
    const unsent = useChatStore
      .getState()
      .queuedMessages.some(
        (m) => isSandboxHeldSend(m, conversationId) && m.sandboxStartDeadline <= now,
      );
    if (unsent) {
      failSandboxHeldSend(conversationId, null, SANDBOX_HOLD_EXPIRED_MESSAGE);
      return;
    }
    // A session not ready to send yet keeps the message queued: try again until it gives up.
    if (waiting.some((m) => m.sandboxStartDeadline > now)) {
      scheduleSandboxHoldRetry(conversationId);
    }
  }, SANDBOX_HOLD_RETRY_MS);
  sandboxHoldRetryTimers.set(conversationId, timer);
}

/**
 * Give up on sandbox-held sends: mark them for the user's Retry (a failed head also holds the
 * messages behind it), stop the resend timer, and show the reason in the transcript. A null
 * message fails all of the conversation's held sends.
 */
function failSandboxHeldSend(
  conversationId: string,
  message: QueuedMessage | null,
  reason: string,
): void {
  clearSandboxHoldRetry(conversationId);
  setActive((s) => {
    const failed = (m: QueuedMessage): QueuedMessage => {
      const { sandboxStartDeadline: _deadline, waitingForHost: _held, ...rest } = m;
      return { ...rest, requiresRetry: true };
    };
    if (message !== null) {
      const at = s.queuedMessages.findIndex((m) => m.conversationId === conversationId);
      const index = at === -1 ? s.queuedMessages.length : at;
      return {
        queuedMessages: [
          ...s.queuedMessages.slice(0, index),
          failed(message),
          ...s.queuedMessages.slice(index),
        ],
      };
    }
    return {
      queuedMessages: s.queuedMessages.map((m) =>
        isSandboxHeldSend(m, conversationId) ? failed(m) : m,
      ),
    };
  });
  setterFor(conversationId)((s) => ({
    blocks: [...s.blocks, makeClientErrorBlock(reason, "")],
  }));
}

/**
 * Queue a send refused for an offline host or a starting sandbox; it waits ahead of the
 * conversation's queue until released. `notice` is the server's text; a sandbox hold shows its own.
 */
function holdSendForHost(
  conversationId: string,
  notice: string,
  message: Omit<QueuedMessage, "queueId" | "conversationId">,
): void {
  const code =
    message.sandboxStartDeadline !== undefined ? SANDBOX_STARTING_CODE : HOST_OFFLINE_CODE;
  queueSeq += 1;
  const held: QueuedMessage = {
    ...message,
    queueId: `q_${queueSeq}`,
    conversationId,
    waitingForHost: true,
  };
  setActive((s) => {
    const at = s.queuedMessages.findIndex(
      (m) => m.conversationId === conversationId && !m.waitingForHost,
    );
    const index = at === -1 ? s.queuedMessages.length : at;
    return {
      queuedMessages: [...s.queuedMessages.slice(0, index), held, ...s.queuedMessages.slice(index)],
    };
  });
  setterFor(conversationId)((s) => {
    const last = s.blocks[s.blocks.length - 1];
    if (last?.type === "error" && last.code === code) return {};
    // A held send is waiting, not failed.
    return {
      blocks: [
        ...s.blocks,
        {
          // The server's refusal promises no resend (not every client resends); this queue does.
          ...makeClientErrorBlock(
            code === SANDBOX_STARTING_CODE ? SANDBOX_HOLD_NOTICE : notice,
            code,
          ),
          level: "info",
          title:
            code === SANDBOX_STARTING_CODE ? SANDBOX_HOLD_NOTICE_TITLE : HOST_HOLD_NOTICE_TITLE,
        },
      ],
    };
  });
  if (code === SANDBOX_STARTING_CODE) scheduleSandboxHoldRetry(conversationId);
}

/**
 * Release a background conversation's host-held sends once the sidebar row shows the host
 * back (same rules as `useReleaseHostHeldSends` for the open session). Returns false while
 * the queue must keep waiting.
 */
function releaseBackgroundHostHold(
  conversationId: string,
  hostOnline: boolean | null | undefined,
  now: number,
): boolean {
  const { queuedMessages, releaseHostHeldMessages } = useChatStore.getState();
  // A send in flight may be refused back into a hold, which should not wait out a recheck.
  const posting = backgroundFlushInFlight.has(conversationId);
  const held = waitsForHost(queuedMessages, conversationId);
  if (hostOnline === false && (held || posting)) backgroundHostSeenOffline.add(conversationId);
  if (!held) {
    if (!posting) forgetBackgroundHostHold(conversationId);
    return true;
  }
  const release = hostHoldRelease(hostOnline, backgroundHostSeenOffline.has(conversationId));
  if (release === "hold") return false;
  if (release === "recheck") {
    const recheckAt = backgroundHostRecheckAt.get(conversationId) ?? now + HOST_HOLD_RECHECK_MS;
    if (recheckAt > now) {
      scheduleBackgroundHostRecheck(conversationId, recheckAt);
      return false;
    }
  }
  forgetBackgroundHostHold(conversationId);
  releaseHostHeldMessages(conversationId);
  return true;
}

/**
 * Drop hold state for conversations that no longer have background held sends: opened, held
 * sends removed, or now drained by their entry. A later hold there must start fresh.
 */
function forgetStaleBackgroundHostHolds(
  queuedMessages: QueuedMessage[],
  activeConversationId: string | null,
): void {
  const tracked = new Set([
    ...backgroundHostSeenOffline,
    ...backgroundHostRecheckAt.keys(),
    ...backgroundHostRecheckTimers.keys(),
  ]);
  for (const id of tracked) {
    if (
      id === activeConversationId ||
      entryDrainedQueues.has(id) ||
      (!waitsForHost(queuedMessages, id) && !backgroundFlushInFlight.has(id))
    ) {
      forgetBackgroundHostHold(id);
    }
  }
}

/**
 * Re-run the whole background flush at `recheckAt`. One timer per conversation; any
 * conversation it finds ready may send.
 */
function scheduleBackgroundHostRecheck(conversationId: string, recheckAt: number): void {
  backgroundHostRecheckAt.set(conversationId, recheckAt);
  const armed = backgroundHostRecheckTimers.get(conversationId);
  if (armed?.at === recheckAt) return;
  if (armed !== undefined) clearTimeout(armed.timer);
  const timer = setTimeout(
    () => {
      backgroundHostRecheckTimers.delete(conversationId);
      useChatStore.getState().flushBackgroundQueues();
    },
    Math.max(0, recheckAt - Date.now()),
  );
  backgroundHostRecheckTimers.set(conversationId, { at: recheckAt, timer });
}

function forgetBackgroundHostHold(conversationId: string): void {
  backgroundHostSeenOffline.delete(conversationId);
  backgroundHostRecheckAt.delete(conversationId);
  const armed = backgroundHostRecheckTimers.get(conversationId);
  if (armed !== undefined) clearTimeout(armed.timer);
  backgroundHostRecheckTimers.delete(conversationId);
}

/** Queue a refused message ahead of the conversation's others, behind those refused before it. */
function insertRefused(message: QueuedMessage & { rateLimit: { order: number } }): void {
  setActive((s) => {
    const at = s.queuedMessages.findIndex(
      (m) =>
        m.conversationId === message.conversationId &&
        (m.rateLimit === undefined || m.rateLimit.order > message.rateLimit.order),
    );
    const index = at === -1 ? s.queuedMessages.length : at;
    return {
      queuedMessages: [
        ...s.queuedMessages.slice(0, index),
        message,
        ...s.queuedMessages.slice(index),
      ],
    };
  });
}

/**
 * Queue a send that found its conversation's queue held (a rate limit refused an
 * earlier message while this one waited for its turn), right behind the held
 * message, so it doesn't overtake it.
 */
function queueBehindHold(message: QueuedMessage): void {
  // One refused before keeps its place among the refused.
  const rateLimit = message.rateLimit
    ? { ...message.rateLimit, resendAt: null }
    : { retries: 0, resendAt: null, order: (rateLimitOrderSeq += 1) };
  insertRefused({ ...message, rateLimit });
}

/**
 * Put a message the server rate limited (429) back at the head of its conversation's
 * queue, after any refused before it so they keep their order. While its retry budget
 * lasts, the queue waits until the next try, then its flush sends the message again;
 * editing or removing it meanwhile cancels that. Past the budget it waits for the
 * user's Retry, and the conversation shows a calm notice.
 */
function requeueRateLimited(
  message: QueuedMessage,
  err: ApiError,
  prior: (RateLimitedRetries & { order?: number }) | undefined,
): void {
  const next = rateLimitedRetryAt(err, prior);
  const order = prior?.order ?? (rateLimitOrderSeq += 1);
  const requeued: QueuedMessage & { rateLimit: { order: number } } =
    next === null
      ? {
          ...message,
          requiresRetry: true,
          rateLimit: { retries: prior?.retries ?? 0, since: prior?.since, resendAt: null, order },
        }
      : {
          ...message,
          requiresRetry: undefined,
          rateLimit: { retries: next.retries, since: next.since, resendAt: next.at, order },
        };
  insertRefused(requeued);
  if (next === null) {
    const { message: notice, code } = describeSendFailure(err);
    // Tied to its message: a later give-up replaces it, and the message's delivery retracts it.
    const stableId = message.stableId;
    const sentText = setterForState(message.conversationId)?.isNativeTerminalSession
      ? messageContentText(pendingMessageContent(message.text, message.files))
      : "";
    setterFor(message.conversationId)((s) => ({
      blocks: [
        ...(stableId === undefined
          ? s.blocks
          : s.blocks.filter((b) => b.type !== "error" || b.unansweredSend?.stableId !== stableId)),
        {
          ...makeClientErrorBlock(notice, code),
          level: "info",
          title: notice,
          ...(stableId === undefined
            ? {}
            : { unansweredSend: { stableId, ...(sentText ? { text: sentText } : {}) } }),
        },
      ],
    }));
    return;
  }
  setTimeout(
    () =>
      setActive((s) => {
        const held = s.queuedMessages.find((m) => m.queueId === message.queueId);
        // Edited or removed since, or held again for a later try: nothing to release.
        if (held?.rateLimit?.resendAt !== next.at) return {};
        const released = { ...held, rateLimit: { ...held.rateLimit, resendAt: null } };
        return { queuedMessages: s.queuedMessages.map((m) => (m === held ? released : m)) };
      }),
    Math.max(0, next.at - Date.now()),
  );
}

function queuedSendOptions(
  message: QueuedMessage,
  batchOrder?: ReadonlyMap<string, number>,
): SendOptions {
  const stableId = message.stableId ?? randomUUID().replace(/-/g, "");
  return {
    command: message.command,
    replyDraft: message.replyDraft,
    stableId,
    pinnedConversationId: message.conversationId,
    // A manual Retry starts a fresh sandbox wait.
    ...(message.sandboxStartDeadline !== undefined && !message.requiresRetry
      ? { sandboxStartDeadline: message.sandboxStartDeadline }
      : {}),
    // A manual Retry, after the budget ran out, starts a fresh one in the same place.
    rateLimitRetries: message.requiresRetry
      ? { retries: 0, order: message.rateLimit?.order }
      : (message.rateLimit ?? { retries: 0 }),
    onError: (error) => {
      setActive((s) => {
        if (s.queuedMessages.some((m) => m.queueId === message.queueId)) return {};
        // Keep failed sends in batch order, ahead of newly queued messages.
        const index = s.queuedMessages.findIndex(
          (m) =>
            m.conversationId === message.conversationId &&
            (!m.requiresRetry ||
              (batchOrder?.get(m.queueId) ?? -1) > (batchOrder?.get(message.queueId) ?? -1)),
        );
        const at = index === -1 ? s.queuedMessages.length : index;
        return {
          queuedMessages: [
            ...s.queuedMessages.slice(0, at),
            // Failed for another reason than a rate limit: it reads as an ordinary failure
            // but keeps its place among refused messages.
            {
              ...message,
              stableId,
              requiresRetry: true,
              ...(message.rateLimit
                ? { rateLimit: { ...message.rateLimit, resendAt: null, failed: true as const } }
                : {}),
            },
            ...s.queuedMessages.slice(at),
          ],
        };
      });
      setterFor(message.conversationId)((s) => ({
        blocks: [...s.blocks, makeClientErrorBlock(error, "")],
      }));
    },
  };
}

type Setter = (partial: Partial<ChatState> | ((state: ChatState) => Partial<ChatState>)) => void;
type Getter = () => ChatState;

// zustand's unwrapped setter, captured before the routing wrapper below
// replaces it. Writes the root store's own fields with no re-splitting — used by
// the mirror and by the app-global half of a routed patch.
const rootSetState = useChatStore.setState;

// ── Origin-wide stream slots ─────────────────────────────
//
// One held slot == one live stream this tab is counted for against the shared,
// cross-tab cap (see `streamSlots`). Keyed by conversation id.
const heldStreamSlots = new Map<string, StreamSlot>();
// The pump that holds each slot. A rebind's pump takes the slot over, so the
// pump it replaced must not release it when it exits.
const streamSlotOwners = new Map<string, AbortController>();

/**
 * Take an origin-wide stream slot for `id` before opening its stream.
 *
 * Tries for a free slot; if the origin is saturated, reclaims one of THIS tab's
 * own background streams (LRU, unpinned) and retries — awaiting the reclaimed
 * slot's release so the freed lock is observable before the re-check, rather
 * than racing it and over-evicting. Returns whether a slot is now held.
 *
 * Returns false only when a fresh tab finds every slot held by OTHER tabs and
 * has nothing of its own to reclaim; the active conversation then opens over
 * budget (the caller proceeds anyway) and the too-many-tabs banner is raised.
 */
async function acquireStreamSlot(id: string, owner: AbortController): Promise<boolean> {
  // Rebinding a still-slotted stream: the new pump takes the slot over at once,
  // so the pump it replaces can't release it while the new bind is waiting.
  if (heldStreamSlots.has(id)) {
    streamSlotOwners.set(id, owner);
    return true;
  }
  let slot = await getStreamSlotManager().tryAcquire();
  // Inherently sequential: each iteration must fully release a reclaimed slot
  // (so the freed lock is observable) before re-checking, or we'd over-evict.
  /* eslint-disable no-await-in-loop */
  while (slot === null) {
    const evictedId = conversationRegistry.evictLruEvictable(id);
    if (evictedId === null) break;
    const evictedSlot = heldStreamSlots.get(evictedId);
    if (evictedSlot !== undefined) {
      heldStreamSlots.delete(evictedId);
      streamSlotOwners.delete(evictedId);
      await evictedSlot.release();
    }
    slot = await getStreamSlotManager().tryAcquire();
  }
  /* eslint-enable no-await-in-loop */
  if (slot !== null) {
    heldStreamSlots.set(id, slot);
    streamSlotOwners.set(id, owner);
  }
  setStreamBudgetExceeded(slot === null);
  return slot !== null;
}

/** Hand back `id`'s stream slot when its stream ends (pump exits / disposed). */
function releaseStreamSlot(id: string): void {
  const slot = heldStreamSlots.get(id);
  if (slot === undefined) return;
  heldStreamSlots.delete(id);
  streamSlotOwners.delete(id);
  void slot.release();
}

/** Hand back `id`'s stream slot if `owner`'s pump still holds it. */
function releaseOwnedStreamSlot(id: string, owner: AbortController): void {
  if (streamSlotOwners.get(id) === owner) releaseStreamSlot(id);
}

/**
 * Raise or clear the too-many-tabs banner. A fresh over-budget episode
 * (false→true) un-dismisses it; clearing leaves the dismissed flag alone since
 * the banner is hidden while within budget regardless.
 */
function setStreamBudgetExceeded(exceeded: boolean): void {
  if (useChatStore.getState().streamBudgetExceeded === exceeded) return;
  rootSetState(
    exceeded
      ? { streamBudgetExceeded: true, streamBudgetBannerDismissed: false }
      : { streamBudgetExceeded: false },
  );
}

// ── Conversation entries ─────────────────────────────────
//
// The streaming machinery (`bindStream`, `startStreamPump`, `pumpStreamEvents`,
// the reconcile helpers) is already threaded on `(set, get)`, so pointing it at
// a conversation entry instead of the root store is a matter of handing it a
// different pair. These build that pair.
//
// Reads see the entry's own state merged under the root store's app-global
// fields and actions, so existing code that calls e.g. `get().send(...)` keeps
// working. Writes are split by key: conversation state goes to the entry,
// app-global state to the root store.

/**
 * Whether a conversation is no longer live — evicted, released, or never bound.
 *
 * This is the **liveness** check the streaming machinery runs to decide whether
 * to keep pumping, reconnecting, and writing. It replaced
 * `get().conversationId !== id`, which conflated "still loaded?" with "on
 * screen?" — the same question only while one conversation could be open, and
 * the reason a background pump used to exit at its first reconnect check.
 *
 * Being backgrounded is explicitly NOT a reason to stop: a background stream
 * must keep applying events and must keep reconciling across the ingress'
 * ~5-minute stream recycle, or it goes silently stale.
 */
function isConversationDisposed(id: string): boolean {
  const entry = conversationRegistry.peek(id);
  return entry === undefined || entry.disposed;
}

/**
 * Whether a live entry is actually still current — stream open, snapshot loaded.
 *
 * Registry membership alone does NOT mean "up to date". `startStreamPump` clears
 * `abortController` when it stops for good (a terminal 401/403/404, or `[DONE]`),
 * and a failed `bindStream` leaves `conversationLoadError` set; neither releases
 * the entry. Treating those as live means returning to the conversation paints
 * whatever it held when the stream died and never reopens it — stale until the
 * next send. `switchTo` rebinds when this is false; `ensureBoundSession` makes
 * the same check before POSTing.
 */
export function isConversationStreamCurrent(id: string): boolean {
  const entry = conversationRegistry.peek(id);
  if (entry === undefined || entry.disposed) return false;
  const state = entry.getState();
  return state.abortController !== null && state.conversationLoadError === null;
}

/**
 * Tear down an entry's stream, keeping the entry itself alive.
 *
 * Needed before re-binding a live entry: a failed snapshot leaves
 * `conversationLoadError` set while its pump is still running (`bindStream`
 * catches the error without aborting), so binding again would strand the old
 * pump — two subscribers on one entry, double-applying any delta that carries no
 * item id to dedupe on. Aborting ends the reconnect loop and cancels the
 * in-flight fetch; `bindStream` installs the replacement controller.
 */
function abortConversationStream(entry: ConversationEntry): void {
  const { abortController } = entry.getState();
  if (abortController === null) return;
  abortController.abort();
  entry.setState({ abortController: null });
}

/** A conversation's state if it is still live, else `null`. */
function setterForState(conversationId: string): ChatState | null {
  const entry = conversationRegistry.peek(conversationId);
  return entry === undefined ? null : entryGetter(entry)();
}

/** State and writer for a queue's conversation; omitted means the visible one. */
function queueTarget(
  get: Getter,
  conversationId: string | undefined,
): { state: ChatState; write: Setter } | null {
  if (conversationId === undefined || conversationId === get().conversationId) {
    return { state: get(), write: setActive };
  }
  const state = setterForState(conversationId);
  return state === null ? null : { state, write: setterFor(conversationId) };
}

type LiveSettingField = "reasoningEffort" | "modelOverride";

/** One live pick of a session setting, sharing the confirmed value with overlapping picks. */
interface LiveSettingPick {
  confirm: (value: string | null) => void;
  confirmed: () => string | null;
  done: () => void;
}

/** Last server-confirmed value of each session setting that has picks in flight. */
const confirmedLiveSettings = new Map<string, { value: string | null; picks: number }>();

/**
 * Track a live pick of *field*, starting from *current* when no other pick is in flight.
 *
 * An overlapping pick's optimistic value may never apply, so it is not a fallback.
 */
function trackLiveSettingPick(
  conversationId: string,
  field: LiveSettingField,
  current: string | null,
): LiveSettingPick {
  const key = `${conversationId}:${field}`;
  let entry = confirmedLiveSettings.get(key);
  if (entry === undefined) {
    entry = { value: current, picks: 0 };
    confirmedLiveSettings.set(key, entry);
  }
  entry.picks += 1;
  const tracked = entry;
  return {
    confirm: (value) => {
      tracked.value = value;
    },
    confirmed: () => tracked.value,
    done: () => {
      tracked.picks -= 1;
      if (tracked.picks === 0) confirmedLiveSettings.delete(key);
    },
  };
}

/**
 * Read a session setting after a refused change.
 *
 * The server orders and rolls back live settings changes, so its value is the
 * settled one; an earlier optimistic pick may never have applied. If the lookup
 * fails, fall back to the last value the server confirmed.
 */
async function settledSessionSetting(
  conversationId: string,
  field: LiveSettingField,
  pick: LiveSettingPick,
): Promise<string | null> {
  try {
    const value = (await getSessionSlim(conversationId))[field] ?? null;
    pick.confirm(value);
    return value;
  } catch {
    return pick.confirmed();
  }
}

/**
 * What a live setting holds on the server after a change of it failed or a newer write
 * replaced it. The server may hold that change, a newer one, or neither, so a value the
 * store remembered from before the change could be a pick that never landed.
 *
 * @param read - The setting, from the session.
 * @param fallback - What to show when the session can't be read.
 */
async function serverSettingAfter<T>(
  conversationId: string,
  read: (session: Session) => T,
  fallback: T,
): Promise<T> {
  try {
    return read(await getSessionSlim(conversationId));
  } catch {
    return fallback;
  }
}

/**
 * A setter for a specific conversation, or a no-op when it is no longer live.
 *
 * Late-settling send work (a denied POST, a failure) must land on the
 * conversation it was sent to — not on whatever the user has since switched to.
 * `setActive` would write the visible conversation, which is how a stale
 * failure could clobber an unrelated chat's composer state.
 */
function setterFor(conversationId: string | null): Setter {
  if (conversationId === null) return () => {};
  const entry = conversationRegistry.peek(conversationId);
  if (entry === undefined) return () => {};
  return entrySetter(entry);
}

/**
 * Move conversation state written before a session existed onto its new entry.
 *
 * The landing composer renders an optimistic bubble the moment the user hits
 * send, which is before `createSession` returns — so those writes land on the
 * root store (see `setActive`). This hands them to the entry, so the bubble
 * survives the transition instead of being replaced by the entry's empty
 * initial state.
 */
function adoptPreSessionState(entry: ConversationEntry): void {
  const root = useChatStore.getState() as unknown as Record<string, unknown>;
  const buffered: Record<string, unknown> = {};
  const initial = createInitialConversationState() as unknown as Record<string, unknown>;
  for (const key of Object.keys(initial)) {
    const value = root[key];
    // Only carry values that actually differ from a cold start, so an unrelated
    // field can't be pinned to whatever the previous conversation left behind.
    if (value !== undefined && value !== initial[key]) buffered[key] = value;
  }
  if (Object.keys(buffered).length > 0) {
    entry.setState(buffered as Partial<ConversationState>);
  }
}

/** Read an entry's conversation state as if it were the whole `ChatState`. */
function entryGetter(entry: ConversationEntry): Getter {
  return () =>
    ({
      ...useChatStore.getState(),
      ...entry.getState(),
      // The root's `conversationId` names what's ON SCREEN. For an entry it
      // must name the entry itself, so code reading `get().conversationId`
      // sees the conversation it is working on, not the one being viewed.
      conversationId: entry.id,
    }) as ChatState;
}

/**
 * Write to an entry, routing app-global keys to the root store.
 *
 * The split is by key rather than by caller because streaming code can write
 * mixed app and conversation patches. `conversationId` is dropped: an entry's
 * identity is fixed, and letting a patch move it would silently retarget the
 * stream.
 */
function entrySetter(entry: ConversationEntry): Setter {
  return (partial) => {
    const patch = typeof partial === "function" ? partial(entryGetter(entry)()) : partial;
    const conversationPatch: Record<string, unknown> = {};
    const appPatch: Record<string, unknown> = {};
    for (const [key, value] of Object.entries(patch)) {
      if (key === "conversationId") continue;
      if (isConversationStateKey(key)) conversationPatch[key] = value;
      else appPatch[key] = value;
    }
    if (Object.keys(appPatch).length > 0) {
      // Root store directly: this half is app-global by construction, and going
      // through the routing wrapper would re-split it.
      rootSetState(appPatch as unknown as Parameters<typeof rootSetState>[0]);
    }
    if (Object.keys(conversationPatch).length > 0) {
      entry.setState(conversationPatch as Partial<ConversationState>);
    }
  };
}

/**
 * Project an entry's state onto the root store so components keep reading flat
 * fields (`useChatStore((s) => s.blocks)`) without knowing about entries.
 *
 * One-directional by design — entry → root, never back. A bidirectional mirror
 * would make "which copy is the truth" ambiguous the moment they disagreed.
 */
function mirrorActiveEntry(): void {
  const activeId = useChatStore.getState().conversationId;
  if (activeId === null) return;
  const entry = conversationRegistry.peek(activeId);
  if (entry === undefined) return;
  rootSetState(entry.getState() as Parameters<typeof rootSetState>[0]);
}

/**
 * Bind a conversation's live stream WITHOUT making it the on-screen
 * conversation, so a side chat can stream in its Workspace-rail tab beside the
 * still-active main chat. The cold path of `switchTo` minus
 * `setActive`/`mirrorActiveEntry` — it hydrates the entry and opens its stream,
 * but the root projection (what `useChatStore` reads) keeps pointing at the main
 * chat; a side-chat surface reads the child entry via `useConversationEntryState`.
 *
 * No-op when the entry is already live and healthy (stream bound or still
 * loading), and for a blank or client-only (temp) id. When a prior attempt left
 * the entry with a load error, it is released and re-bound so a failed side chat
 * can recover on retry (a plain membership check would strand it forever).
 *
 * @param id Conversation id to stream, e.g. a side-chat child.
 */
export async function ensureConversationStreamed(id: string): Promise<void> {
  if (id === "" || isTempConvId(id)) return;
  const existing = conversationRegistry.peek(id);
  // A dead entry's unsent work is carried into the rebuilt one, as `switchTo` does.
  let carried: ReturnType<typeof unsentWorkOf> | null = null;
  if (existing !== undefined) {
    // Reuse only while a load is in flight (guards a double-bind) or the stream
    // is actually live. A non-reconnectable `server_closed` tears down the
    // controller WITHOUT setting a load error, so an error-free entry can still
    // be dead — reusing it would strand a remounted pane on stale state. This
    // mirrors switchTo's `isConversationStreamCurrent` liveness gate.
    if (existing.getState().loadingConversation || isConversationStreamCurrent(id)) return;
    // Dead or failed: drop the entry so the acquire below rebinds.
    carried = unsentWorkOf(existing.getState());
    conversationRegistry.release(id);
  }
  const entry = conversationRegistry.acquire(id);
  entry.setState({
    loadingConversation: true,
    conversationLoadError: null,
    ...(carried !== null && hasUnsentWorkToCarry(carried) ? carried : {}),
  });
  await bindStream(id, entrySetter(entry), entryGetter(entry), true);
}

// Route `useChatStore.setState` so a conversation-scoped write reaches the
// active entry rather than the root store's projection of it.
//
// Without this, a caller that reaches for the store directly — the load-test
// harness, the test suite's ~230 state seeds — would write to the projection and
// have it silently overwritten by the next mirror. Wrapping the store's own
// setter keeps `useChatStore.setState({ blocks })` meaning what it always meant:
// "set the visible conversation's blocks".
useChatStore.setState = ((partial: unknown, replace?: boolean) => {
  const patch =
    typeof partial === "function"
      ? (partial as (s: ChatState) => Partial<ChatState>)(useChatStore.getState())
      : (partial as Partial<ChatState>);
  // A patch that names a conversation makes it the active one, binding an entry
  // if needed. Production reaches this through `switchTo`; this covers the
  // direct-store callers (the load-test harness, the test suite's state seeds),
  // for which "set conversationId and some blocks" has always meant "make this
  // the conversation being viewed".
  if ("conversationId" in patch) {
    const nextId = patch.conversationId ?? null;
    if (nextId !== useChatStore.getState().conversationId) {
      rootSetState({ conversationId: nextId } as Parameters<typeof rootSetState>[0]);
      conversationRegistry.setActive(nextId);
      if (nextId !== null) conversationRegistry.acquire(nextId);
    }
  }
  const active = conversationRegistry.getActive();
  if (active === null || replace === true) {
    return rootSetState(partial as Parameters<typeof rootSetState>[0], replace as never);
  }
  const conversationPatch: Record<string, unknown> = {};
  const appPatch: Record<string, unknown> = {};
  for (const [key, value] of Object.entries(patch)) {
    if (isConversationStateKey(key)) conversationPatch[key] = value;
    else appPatch[key] = value;
  }
  if (Object.keys(appPatch).length > 0) {
    rootSetState(appPatch as unknown as Parameters<typeof rootSetState>[0]);
  }
  if (Object.keys(conversationPatch).length > 0) {
    // The entry's change notification mirrors this back onto the root store.
    active.setState(conversationPatch as Partial<ConversationState>);
  }
}) as typeof useChatStore.setState;

// Keep the root store's flat fields in step with whichever entry is on screen.
conversationRegistry.subscribe((id) => {
  if (useChatStore.getState().conversationId !== id) return;
  const state = conversationRegistry.peek(id)?.getState();
  if (state !== undefined) rootSetState(state as Parameters<typeof rootSetState>[0]);
});

// A side chat's queue drains off its own entry, since no page effect watches it.
const entryDrainedQueues = new Set<string>();
const scheduledEntryFlushes = new Set<string>();
function watchEntryQueue(conversationId: string): void {
  if (useChatStore.getState().queuedMessages.some((m) => m.conversationId === conversationId)) {
    entryDrainedQueues.add(conversationId);
  }
}
function scheduleEntryFlush(id: string): void {
  if (!entryDrainedQueues.has(id) || scheduledEntryFlushes.has(id)) return;
  scheduledEntryFlushes.add(id);
  // Defer past the current write so a send's own state changes can't flush twice.
  queueMicrotask(() => {
    scheduledEntryFlushes.delete(id);
    const { queuedMessages, maybeFlushQueuedHead } = useChatStore.getState();
    if (queuedMessages.some((m) => m.conversationId === id)) maybeFlushQueuedHead(id);
    else entryDrainedQueues.delete(id);
  });
}
conversationRegistry.subscribe(scheduleEntryFlush);
// A sandbox that failed to start will not take a send held for it.
conversationRegistry.subscribe((id) => {
  const sandboxStatus = conversationRegistry.peek(id)?.getState().sandboxStatus;
  if (sandboxStatus?.stage !== "failed" || outdatedSandboxFailures.has(sandboxStatus)) return;
  if (!useChatStore.getState().queuedMessages.some((m) => isSandboxHeldSend(m, id))) return;
  const reason = sandboxStatus.error;
  failSandboxHeldSend(
    id,
    null,
    `The session's managed sandbox failed to launch${reason ? `: ${reason}` : "."}`,
  );
});
// A moved total (live event, usage read or reconnect) means some agent's cost moved.
useChatStore.subscribe((state, previous) => {
  if (
    queryClient === null ||
    state.conversationId !== previous.conversationId ||
    state.sessionCostUsd === previous.sessionCostUsd
  ) {
    return;
  }
  invalidateAgentCosts(queryClient);
});
// Queue edits (release, delete, reorder, a failed send's return) land on the root, not the entry.
useChatStore.subscribe((state, previous) => {
  if (state.queuedMessages === previous.queuedMessages) return;
  for (const id of entryDrainedQueues) scheduleEntryFlush(id);
});
// The queue lives only in memory; keep each session's queued messages for a reload (see
// `unsentSendToRestore`). Attachments stay behind, as for an unanswered send.
useChatStore.subscribe((state, previous) => {
  if (state.queuedMessages === previous.queuedMessages) return;
  const authorId = getCurrentUserId();
  const touched = [...previous.queuedMessages, ...state.queuedMessages];
  const queuedHere = new Set(touched.map((m) => m.stableId));
  for (const id of new Set(touched.map((m) => m.conversationId))) {
    // A record this page never queued is an earlier page's, kept for its session's next load.
    const earlier = peekQueuedSends(id).filter((send) => !queuedHere.has(send.stableId));
    const kept = state.queuedMessages.flatMap((m) =>
      authorId === null ||
      m.conversationId !== id ||
      m.stableId === undefined ||
      m.command !== undefined ||
      m.offScreen ||
      !m.text.trim()
        ? []
        : [{ stableId: m.stableId, text: m.text, authorId, replyDraft: m.replyDraft }],
    );
    rememberQueuedSends(id, [...earlier, ...kept]);
  }
});
// Without a live entry there's no status to watch; the queue waits until the side chat reopens.
conversationRegistry.subscribeDisposed((id) => {
  entryDrainedQueues.delete(id);
  // Eviction can drop the entry of a background conversation whose held sends still wait
  // in the root queue; their recheck must outlive it.
  if (!waitsForHost(useChatStore.getState().queuedMessages, id)) forgetBackgroundHostHold(id);
});
// The open session's held sends belong to `useReleaseHostHeldSends`; a background hold
// starting later must not inherit this one's offline sighting or retry time.
useChatStore.subscribe((state, previous) => {
  if (state.conversationId === previous.conversationId) return;
  if (state.conversationId !== null) forgetBackgroundHostHold(state.conversationId);
  // Arm the left session's recheck; deferred past this change's other subscribers.
  const left = previous.conversationId;
  if (left !== null && waitsForHost(state.queuedMessages, left)) {
    queueMicrotask(() => useChatStore.getState().flushBackgroundQueues());
  }
});

type NativeModelFamily = "claude" | "codex";

/**
 * Resolve the native model family from a session snapshot.
 *
 * The wrapper label is authoritative. Custom YAML agents carry no
 * presentation label, so for label-less sessions the resolved harness is the
 * fallback — mirroring the composer capability gates, so a custom
 * codex-native session keeps its reported model in the composer label.
 *
 * :param session: Session snapshot from the API.
 * :returns: ``"claude"`` / ``"codex"`` for native sessions, else ``null``.
 */
function nativeModelFamilyForSession(
  session: Pick<Session, "labels" | "harness">,
): NativeModelFamily | null {
  const wrapper = session.labels?.["omnigent.wrapper"];
  switch (wrapper) {
    case "claude-code-native-ui":
      return "claude";
    case "codex-native-ui":
      return "codex";
    default:
      return wrapper == null && session.harness === "codex-native" ? "codex" : null;
  }
}

/**
 * Ensure the store has a bound session with a live SSE stream, creating
 * one if there is no conversation yet. Returns the session id. Shared by
 * `send` and `sendSlashCommand` so the two POST entry points can't drift
 * in how they create or rebind sessions.
 *
 * :param agentId: Agent to create a fresh session for when none exists,
 *     e.g. ``"ag_abc123"``.
 * :param set: zustand setter.
 * :param get: zustand getter.
 * :param opts: Optional callbacks; ``onConversationCreated`` fires with
 *     the new session id the moment it's known (for eager URL promotion).
 * :param pinnedConversationId: Session id captured at send submit time,
 *     e.g. ``"conv_abc123"``; the send routes here even after a session
 *     switch. ``null`` / ``undefined`` falls back to the live
 *     ``conversationId`` (brand-new-chat path).
 * :param onSessionResolved: Fires with the new session id the instant
 *     ``createSession`` returns — BEFORE the id is published to the store, so
 *     the caller can move its send-chain slot onto the real id before any other
 *     send can resolve that id and key an empty chain. See `enterSendChain`.
 * :returns: The bound session id.
 * :raises Error: Re-raises a ``conversationLoadError`` if a needed rebind
 *     of an existing session fails to establish the stream.
 */
async function ensureBoundSession(
  agentId: string,
  get: Getter,
  opts?: SendOptions,
  pinnedConversationId?: string | null,
  onSessionResolved?: (sessionId: string) => void,
  firstMessage?: string,
): Promise<string> {
  // Use the session pinned at submit time so a queued send still targets
  // where it was composed, not wherever the user switched to meanwhile.
  // Null/undefined → live id: the brand-new-chat path where the session is
  // created here (a late read also avoids a duplicate create on the chain).
  let sessionId = pinnedConversationId ?? get().conversationId;

  if (sessionId === null) {
    // Brand-new-session path. Create empty (the route accepts
    // initial_items but we don't use them — see migration plan R13:
    // initial_items dispatch synchronously inside create_session,
    // before we can subscribe to /stream, so early events can be
    // missed). Bind the stream FIRST, then post the first message.
    const creationAttempt = beginSessionCreation();
    let session: Awaited<ReturnType<typeof createSession>>;
    try {
      session = await createSession(agentId, []);
    } catch (error) {
      noteSessionCreationFailed(creationAttempt);
      throw error;
    }
    sessionId = session.id;
    // Register the create_session span (see interactionTelemetry). This path
    // sends no host params, so the server always makes an external ("computer")
    // session — managed sandboxes are created by the New Chat dialog, which
    // registers itself.
    markSessionCreated(sessionId, "computer");
    noteSessionCreatedHere(sessionId, firstMessage ?? null, creationAttempt);
    // Claim the send chain for this id NOW, while it is still private to this
    // call. Everything below publishes it (the store write, the navigate
    // callback, the sidebar invalidation) and awaits network work, so a send
    // issued from here on resolves this id — and would find an empty chain and
    // overtake us if our slot were still under the new-session key.
    onSessionResolved?.(sessionId);
    await bindOnlyOnlineRunner(sessionId);
    const entry = conversationRegistry.acquire(sessionId);
    // The landing composer's optimistic bubble (and any status it set) was
    // buffered on the root store because no entry existed yet — hand it over
    // before anything else writes, so the bubble survives the transition.
    adoptPreSessionState(entry);
    // Set boundAgentId/Name from the returned record so the picker doesn't
    // briefly flicker through `null` before bindStream's getSession resolves.
    entry.setState({
      boundAgentId: session.agentId,
      boundAgentName: session.agentName,
      loadingConversation: true,
    });
    useChatStore.setState({ conversationId: sessionId });
    conversationRegistry.setActive(sessionId);
    mirrorActiveEntry();
    opts?.onConversationCreated?.(sessionId);
    queryClient?.invalidateQueries({ queryKey: ["conversations"] });
    await bindStream(sessionId, entrySetter(entry), entryGetter(entry));
  } else {
    const streamCurrent = isConversationStreamCurrent(sessionId);
    const entry = conversationRegistry.acquire(sessionId);
    if (!streamCurrent) {
      // The SSE pump is gone or the last bind failed — most commonly an HTTP
      // intermediary closed the connection on idle, or this conversation was
      // evicted and re-acquired. POSTing without a live pump would queue the
      // message, run the turn, and publish events into an empty subscriber set;
      // the user would never see the response. Rebind first, and fail loud if
      // the rebind itself can't establish the stream.
      //
      // Tear the old pump down first. A snapshot failure leaves
      // `conversationLoadError` set while its pump is STILL OPEN (`bindStream`
      // catches the snapshot error without aborting the controller), so
      // rebinding blind would replace the stored controller and leave two
      // subscribers on one entry — and deltas with no item id, which nothing can
      // dedupe, would then apply twice.
      abortConversationStream(entry);
      entry.setState({ conversationLoadError: null });
      await bindStream(sessionId, entrySetter(entry), entryGetter(entry));
      const loadError = entry.getState().conversationLoadError;
      if (loadError !== null) throw loadError;
    }
  }

  return sessionId;
}

/**
 * Parse a session snapshot's `pending_elicitations` payloads into
 * renderable elicitation blocks.
 *
 * Funnels each raw event dict through the same SSE parser + BlockStream
 * reducer the live path uses, so an ApprovalCard renders identically
 * whether the prompt arrived live, on cold load, or via the reconnect
 * reconcile. Entries that fail to parse are skipped (same policy as the
 * live stream: an unrecognized event must not break the chat).
 */
function pendingElicitationBlocksFromSnapshot(session: Session): AnyBlock[] {
  const events: StreamEvent[] = [];
  for (const raw of session.pendingElicitations ?? []) {
    const evt = parseEvent("response.elicitation_request", raw);
    if (evt !== null) events.push(evt);
  }
  return events.length > 0 ? new BlockStream().reduceSync(events) : [];
}

/**
 * Reconcile pending ApprovalCards against a fresh session snapshot.
 *
 * Re-fetches the session and flips any still-shown elicitation card whose
 * id is no longer in the snapshot's `pendingElicitations` to "resolved
 * elsewhere" — the same end state the `response.elicitation_resolved` SSE
 * event produces. This is the recovery path for a backgrounded tab that
 * missed that event (e.g. the approval was answered in the native-terminal
 * popup while the web tab was hidden). No-op when the session changed mid-
 * fetch, the fetch fails (transient — the next focus retries), or nothing
 * is stale.
 *
 * @param id - Conversation/session id to reconcile.
 */
async function reconcilePendingElicitations(id: string): Promise<void> {
  if (queryClient === null) return;
  let session: Session;
  try {
    session = await queryClient.fetchQuery({
      queryKey: ["session", id],
      queryFn: () => getSessionSlim(id),
      staleTime: 0,
      retry: false,
    });
  } catch {
    return;
  }
  // Liveness, not foreground: every live conversation reconciles, so a
  // background one that missed `response.elicitation_resolved` doesn't keep
  // showing a card that was already answered elsewhere. Gating on the visible
  // conversation made a background reconcile fetch the snapshot and discard it.
  if (isConversationDisposed(id)) return;
  const stillPending = new Set(
    (session.pendingElicitations ?? [])
      .map((e) => (typeof e.elicitation_id === "string" ? e.elicitation_id : null))
      .filter((x): x is string => x !== null),
  );
  setterFor(id)((s) => {
    let changed = false;
    const blocks = s.blocks.map((b) => {
      if (
        b.type === "elicitation" &&
        b.status === "pending" &&
        !stillPending.has(b.elicitationId)
      ) {
        changed = true;
        const updated: ElicitationBlock = {
          ...b,
          status: "responded",
          response: { action: "auto_resolved" },
        };
        return updated;
      }
      return b;
    });
    return changed ? { blocks } : {};
  });
}

/**
 * Show pending MCP startup only until live assistant text supersedes it.
 * Shared by SSE and snapshots so late progress cannot resurrect the band.
 * Settled failures/cancellations remain setup diagnostics, not chat content.
 */
function activeMcpStartup(
  servers: Record<string, McpServerStartup> | null | undefined,
  dismissed: boolean,
): Record<string, McpServerStartup> | null {
  if (dismissed || !servers) return null;
  const anyStarting = Object.values(servers).some((r) => r.status === "starting");
  return anyStarting ? servers : null;
}

function updateMcpStartupLaunch(
  launch: ConversationState["mcpStartupLaunch"],
  pending: boolean,
): ConversationState["mcpStartupLaunch"] {
  return pending === launch.pending
    ? launch
    : { pending, dismissed: pending ? false : launch.dismissed };
}

/** Joined requests may predate live text, so they cannot prove a new launch. */
function mcpStartupBeforeSnapshot(
  id: string,
  state: Pick<ConversationState, "mcpStartupLaunch"> | null,
): ConversationState["mcpStartupLaunch"] | undefined {
  if (queryClient?.getQueryState(["session", id])?.fetchStatus === "fetching") return undefined;
  return state?.mcpStartupLaunch;
}

function mcpStartupSnapshotPatch(
  session: Session,
  state: Pick<ConversationState, "mcpStartupLaunch">,
  launchBeforeFetch: ConversationState["mcpStartupLaunch"] | undefined,
): Pick<ConversationState, "mcpStartup" | "mcpStartupLaunch"> {
  // Fresh text creates a new latch object; older snapshots cannot rearm it.
  const launch =
    state.mcpStartupLaunch === launchBeforeFetch
      ? updateMcpStartupLaunch(state.mcpStartupLaunch, session.terminalPending ?? false)
      : state.mcpStartupLaunch;
  return {
    mcpStartupLaunch: launch,
    mcpStartup: activeMcpStartup(session.mcpStartup, launch.dismissed),
  };
}

/**
 * Store fields derived from the session's agent binding, computed from a
 * session snapshot.
 *
 * Shared by `bindStream` (cold load / rebind) and the
 * `session.agent_changed` refresh so the two paths can't drift on which
 * fields describe "what agent/harness is this session on". Most
 * importantly `isNativeTerminalSession`: native-terminal wrappers
 * (claude-native / codex-native) defer user-message persistence to the
 * transcript round-trip, so the `session.status` handler must not clear
 * their optimistic bubbles on a transient idle — a stale `false` here
 * after an in-place sdk→native agent switch is exactly the
 * "first message disappears then reappears" bug.
 *
 * Deliberately excludes turn-lifecycle state (`sessionStatus`,
 * `pendingUserMessages`, `blocks`) and usage counters — those are owned
 * by their own SSE events and must not be clobbered by a late snapshot.
 */
function sessionBindingPatch(
  session: Session,
  state: Pick<
    ConversationState,
    | "mcpStartupLaunch"
    | "sessionModelSeeded"
    | "llmModel"
    | "sessionModelOverride"
    | "sandboxActionDismissed"
  >,
  launchBeforeFetch: ConversationState["mcpStartupLaunch"] | undefined,
): Pick<
  ChatState,
  | "isNativeTerminalSession"
  | "nativeVendorOwnsModel"
  | "sessionModelSeeded"
  | "boundAgentId"
  | "boundAgentName"
  | "llmModel"
  | "pendingModelChange"
  | "sessionModelOverride"
  | "sessionHarness"
  | "subAgentName"
  | "costControlModeOverride"
  | "subagentRoutingOverride"
  | "codexPlanMode"
  | "claudePermissionMode"
  | "codexApprovalMode"
  | "contextWindow"
  | "gitBranch"
  | "codexModelOptions"
  | "terminalPending"
  | "sandboxStatus"
  | "sandboxActionDismissed"
  | "startupPending"
  | "failedInputs"
  | "mcpStartup"
  | "mcpStartupLaunch"
> {
  const retainModelSeed = state.sessionModelSeeded && session.llmModel == null;
  return {
    isNativeTerminalSession: isNativeTerminalSessionFn(session),
    // Native wrapper whose model lives in the vendor TUI (no Omnigent picker):
    // qwen/goose/cursor/pi/opencode. nativeModelFamilyForSession is non-null
    // only for claude-/codex-native, which keep the composer model label.
    nativeVendorOwnsModel:
      isNativeTerminalSessionFn(session) && nativeModelFamilyForSession(session) === null,
    boundAgentId: session.agentId,
    boundAgentName: session.agentName,
    llmModel: retainModelSeed ? state.llmModel : (session.llmModel ?? null),
    sessionModelSeeded: retainModelSeed,
    pendingModelChange: null,
    sessionModelOverride: retainModelSeed
      ? state.sessionModelOverride
      : (session.modelOverride ?? null),
    sessionHarness: session.harness ?? null,
    subAgentName: session.subAgentName ?? null,
    costControlModeOverride: session.costControlModeOverride ?? null,
    subagentRoutingOverride: session.subagentRoutingOverride ?? null,
    codexPlanMode: codexPlanModeFromSession(session),
    claudePermissionMode: isNativeTerminalSessionFn(session)
      ? (claudePermissionModeFromSession(session) ?? "")
      : "",
    codexApprovalMode: isCodexNativeSession(session)
      ? (codexApprovalModeFromSession(session) ?? "")
      : "",
    contextWindow: session.contextWindow ?? null,
    gitBranch: session.gitBranch ?? null,
    codexModelOptions: session.codexModelOptions ?? [],
    terminalPending: session.terminalPending ?? false,
    sandboxStatus: session.sandboxStatus ?? null,
    // A reload that shows the launch moved on ends the dismissal of its last warning.
    sandboxActionDismissed:
      session.sandboxStatus?.stage === "action_required" ? state.sandboxActionDismissed : null,
    ...startupInputsPatch(session),
    ...mcpStartupSnapshotPatch(session, state, launchBeforeFetch),
  };
}

/** The managed-startup state a session snapshot reports. */
function startupInputsPatch(
  session: Session,
): Pick<ConversationState, "startupPending" | "failedInputs"> {
  return {
    // "ready" with saved inputs left: a native first input awaits its transcript
    // receipt, and the server still saves new messages behind it.
    startupPending:
      session.labels?.["omnigent.startup"] === "pending" ||
      (session.labels?.["omnigent.startup"] === "ready" &&
        (session.pendingInputs ?? []).length > 0),
    failedInputs: session.failedInputs ?? [],
  };
}

/**
 * Drop the optimistic bubbles a snapshot's undelivered inputs replace.
 *
 * Matches one-to-one: by pending id when the bubble knows it (snapshot-replayed,
 * or an accepted follow-up), otherwise by text for this tab's accepted first
 * message (no server id, and its attachments were stored under new file ids).
 *
 * @param pending - The conversation's optimistic user bubbles.
 * @param failedInputs - The snapshot's `failedInputs`.
 * @returns `pending` itself when nothing matched, else the remaining bubbles.
 */
export function withoutFailedInputs(
  pending: PendingUserMessage[],
  failedInputs: PendingInput[],
): PendingUserMessage[] {
  if (failedInputs.length === 0 || pending.length === 0) return pending;
  const unmatched = [...failedInputs];
  const remaining = pending.filter((message) => {
    // A snapshot-replayed bubble is keyed by its server id.
    const serverId = message.pendingId ?? message.tempId;
    const index = unmatched.findIndex(
      (input) =>
        input.pendingId === serverId ||
        (message.pendingId === undefined &&
          message.posted === true &&
          messageContentText(input.content) === messageContentText(message.content)),
    );
    if (index === -1) return true;
    unmatched.splice(index, 1);
    return false;
  });
  return remaining.length === pending.length ? pending : remaining;
}

/**
 * Re-derive the agent-binding-dependent store state from a fresh session
 * snapshot, after a `session.agent_changed` SSE event.
 *
 * The change happens without a navigation, so the URL-driven
 * `switchTo`/`bindStream` path never re-runs; this is the only thing
 * that updates the store's binding state. Fetches through the shared `["session", id]` query key with
 * `staleTime: 0` so the React-query consumers (header, pickers) get the
 * fresh snapshot too. No-op when the session changed mid-fetch or the
 * fetch fails (transient — any later rebind re-derives from scratch).
 *
 * @param id - Conversation/session id whose binding changed.
 */
async function refreshSessionBinding(id: string): Promise<void> {
  if (queryClient === null) return;
  const launchBeforeFetch = mcpStartupBeforeSnapshot(id, setterForState(id));
  let session: Session;
  try {
    session = await queryClient.fetchQuery({
      queryKey: ["session", id],
      queryFn: () => getSessionSlim(id),
      staleTime: 0,
      retry: false,
    });
  } catch {
    return;
  }
  void queryClient?.invalidateQueries({ queryKey: ["skills", id] });
  // Apply to the conversation this refresh was for, not whichever is on screen:
  // an agent switch in a backgrounded conversation must still re-derive its
  // binding (most importantly `isNativeTerminalSession`, which gates the
  // optimistic-bubble lifecycle). `setterFor` no-ops once it is evicted.
  setterFor(id)((s) => sessionBindingPatch(session, s, launchBeforeFetch));
}

// The newest startup re-read per conversation. Read numbers are never reused, so
// an older read that lands later can't pass for the newest.
let startupReadCount = 0;
const startupReads = new Map<string, number>();

/**
 * Re-read a session's undelivered startup messages after its launch failed or
 * one of them was delivered, so they show (or stop showing) as undelivered.
 *
 * A launch can report "failed" before the server has marked its saved inputs
 * failed, then again once it has, and a delivery can land while a read is out;
 * each starts a fresh read rather than joining one in flight, and only the
 * newest applies. The snapshot also ends the startup state a failed launch
 * leaves behind.
 *
 * @param id - Conversation/session id to re-read.
 */
async function refreshFailedInputs(id: string): Promise<void> {
  startupReadCount += 1;
  const read = startupReadCount;
  startupReads.set(id, read);
  let session: Session | null = null;
  try {
    session = await getSessionSlim(id);
  } catch {
    // The next bind reads the snapshot again.
  }
  if (startupReads.get(id) !== read) return;
  startupReads.delete(id);
  if (session === null) return;
  const fresh = session;
  queryClient?.setQueryData(["session", id], fresh);
  setterFor(id)((s) => {
    const startup = startupInputsPatch(fresh);
    // Only the startup fields: live events stay newer than this read for the
    // rest, e.g. a "failed" launch stage a replica without the launch doesn't know.
    return {
      ...startup,
      pendingUserMessages: withoutFailedInputs(s.pendingUserMessages, startup.failedInputs),
    };
  });
}

/** Retries of a snapshot load that failed in a way a retry can fix. */
const SNAPSHOT_LOAD_RETRIES = 2;

/**
 * A large first page on a slow phone network can take longer than one read
 * deadline. Each retry waits longer (15, 30, then 60 s), so a slow load still
 * finishes while a hung one stays bounded.
 */
const snapshotLoadDeadlineMs = (attempt: number): number => SESSION_READ_TIMEOUT_MS * 2 ** attempt;

/** Run a session read, rejecting with a retryable timeout if the server never answers. */
async function withReadTimeout<T>(
  read: (signal: AbortSignal) => Promise<T>,
  timeoutMs = SESSION_READ_TIMEOUT_MS,
): Promise<T> {
  const controller = new AbortController();
  let timer: ReturnType<typeof setTimeout> | undefined;
  const timedOut = new Promise<never>((_resolve, reject) => {
    timer = setTimeout(() => {
      const error = new DOMException("session read timed out", "TimeoutError");
      controller.abort(error);
      reject(error);
    }, timeoutMs);
  });
  try {
    // The race also bounds a read that is stuck before it reaches the signal.
    return await Promise.race([read(controller.signal), timedOut]);
  } finally {
    clearTimeout(timer);
  }
}

/**
 * Run a conversation's snapshot load, repeating a failure a retry can fix (a
 * 5xx, or a dropped connection while the server restarts) while the
 * conversation is still open. Other failures, such as a 404, throw at once.
 */
async function withSnapshotRetries<T>(
  id: string,
  load: (attempt: number) => Promise<T>,
): Promise<T> {
  const entry = conversationRegistry.peek(id);
  const stillOpen = () =>
    entry !== undefined && conversationRegistry.peek(id) === entry && !entry.disposed;
  // Sequential by design: each attempt waits for the one before it to fail.
  for (let failures = 0; ; failures += 1) {
    try {
      // eslint-disable-next-line no-await-in-loop
      return await load(failures);
    } catch (error) {
      if (failures >= SNAPSHOT_LOAD_RETRIES || !isRetryableRequestError(error) || !stillOpen()) {
        throw error;
      }
      // eslint-disable-next-line no-await-in-loop
      await new Promise<void>((resolve) => {
        setTimeout(resolve, queryRetryDelay(failures, error));
      });
      if (!stillOpen()) throw error;
    }
  }
}

/**
 * Load a conversation again after its load failed, in place.
 *
 * @param id - The conversation whose snapshot load failed.
 */
export async function retryConversationLoad(id: string): Promise<void> {
  const entry = conversationRegistry.peek(id);
  if (entry === undefined || entry.getState().conversationLoadError === null) return;
  // A failed snapshot leaves the pump open; close it so the new bind is the
  // entry's only subscriber, and drop its live previews, which the new stream
  // replays in full.
  abortConversationStream(entry);
  dropEphemeralInFlightBlocks(id, entrySetter(entry));
  entry.setState({ loadingConversation: true, conversationLoadError: null });
  await bindStream(id, entrySetter(entry), entryGetter(entry), true);
}

function loadRateLimited(id: string): boolean {
  const error = conversationRegistry.peek(id)?.getState().conversationLoadError;
  return error instanceof ApiError && error.status === 429;
}

/**
 * Once a rate limit lifts, load again, one at a time, every open conversation whose
 * load was rate limited. Resolves true when one is refused with 429 again; the rest
 * wait for the next try.
 */
export async function retryRateLimitedConversationLoads(): Promise<boolean> {
  for (const id of conversationRegistry.ids()) {
    if (!loadRateLimited(id)) continue;
    // Sequential by design: stop at the first load the server refuses again.
    // eslint-disable-next-line no-await-in-loop
    await retryConversationLoad(id);
    if (loadRateLimited(id)) return true;
  }
  return false;
}

/**
 * Start the session SSE stream, kick off the pump in the background
 * once the stream connects, then fetch metadata plus the most recent
 * page of item history and merge it into state.blocks.
 *
 * Order matters per the migration plan §R1 ("stream-then-snapshot
 * race") — start the stream request FIRST so events emitted during
 * the history fetch window have a live-tail request to land on.
 * Do not await the stream response before loading the snapshot:
 * proxies can delay SSE headers until data arrives, and pending
 * elicitations must still replay on refresh while the stream is
 * connecting. Dedupe by item id on merge so stream-delivered
 * persisted items don't double-render alongside hydrated ones.
 */
async function bindStream(
  id: string,
  set: Setter,
  get: Getter,
  hydratePending = false,
): Promise<void> {
  racedNativeModelOptions.delete(id);
  const controller = new AbortController();
  const ignoredNativeMessageIds = new Set<string>();
  nativePreviewTombstonesByController.set(controller, ignoredNativeMessageIds);
  // Take an origin-wide stream slot before opening the connection, evicting our
  // own LRU background stream to make room. A fresh tab that finds every slot
  // held by other tabs opens over budget (no slot) and raises the banner.
  await acquireStreamSlot(id, controller);
  if (isConversationDisposed(id)) {
    // Switched away / evicted while awaiting the slot — don't open a dead
    // entry's stream, and hand any slot we took back to the origin.
    releaseOwnedStreamSlot(id, controller);
    return;
  }
  set({ abortController: controller });

  // Opening a conversation URL with no session list loaded yet leaves the
  // session→host map empty, so the SSE stream
  // (and every host-scoped request) would open on the client's own key and route
  // to an arbitrary replica — NOT the one holding this session's runner tunnel. The live tail
  // then subscribes to the wrong replica's event bus and silently delivers
  // nothing (the server swallows the miss; there's no 503 to trigger the keyless
  // retry). The snapshot's launch stage also lives only on that replica. When
  // requests route by host, resolve the session's host_id FIRST (one fast
  // metadata GET that populates the map via sessionFromWire) so the stream and
  // snapshot key correctly. Best-effort: a failed resolve falls through to the
  // client-keyed open (no worse than pre-fix). Re-apply after every resync, see
  // agentbricks/mas/.claude/skills/sync-omnigents/SKILL.md.
  if (isHostRoutingEnabled() && getSessionHost(id) === null) {
    try {
      // Prefer the registered resolver: it walks a hostless sub-agent child up
      // to its host-bound ancestor. Without one, the bare snapshot still seeds
      // a top-level session's own host.
      await (resolveSessionHost(id) ?? getSessionSlim(id));
    } catch {
      // Best-effort: a failed resolve (bad id, transient) falls through to the
      // client-keyed open; the snapshot fetch surfaces the real error.
    }
    // Liveness, not the visible id: a background bind must survive a switch away
    // (that is the whole feature). Only a dispose (evicted) bails — and then the
    // slot taken above has to go back to the origin.
    if (isConversationDisposed(id)) {
      releaseOwnedStreamSlot(id, controller);
      return;
    }
  }

  // The slot is held for the pump's whole lifetime; released when it exits (a
  // terminal close, an abort from switchTo/dispose, or eviction) unless a
  // rebind's pump has taken it over.
  void startStreamPump(id, controller, set, get, ignoredNativeMessageIds).finally(() =>
    releaseOwnedStreamSlot(id, controller),
  );

  // Background tabs can miss the `response.elicitation_resolved` SSE event
  // (browser throttling), so a pending ApprovalCard that was answered on
  // another surface (e.g. the native-terminal popup) would stay stuck until
  // a refresh. When the tab becomes visible again, reconcile against a fresh
  // snapshot so any no-longer-pending card flips to resolved. Removed when
  // the stream unbinds (abort), so it never leaks across conversations.
  if (typeof document !== "undefined") {
    const onVisible = (): void => {
      if (document.visibilityState === "visible") void reconcilePendingElicitations(id);
    };
    document.addEventListener("visibilitychange", onVisible);
    controller.signal.addEventListener("abort", () => {
      document.removeEventListener("visibilitychange", onVisible);
    });
  }

  // Snapshot the session metadata and hydrate the most recent page of
  // item history. The pump may have already pushed blocks by the time
  // this resolves — dedupe by item id.
  // Always refetch the snapshot on bind. A cached session snapshot can
  // be stale after the agent commits new items while the user is viewing
  // another conversation; reusing it drops messages until a page refresh.
  // Bind fetches the whole initial window in one request; nothing loads more
  // until the reader scrolls up (`loadMoreHistory`).
  // The most common failure here is an invalid id in the URL, which fails at
  // once; `withSnapshotRetries` repeats only failures a retry can fix.
  if (queryClient === null) {
    throw new Error("chatStore.bindStream: queryClient not initialized");
  }
  const stateBeforeFetch = get();
  const turnEdgesBeforeFetch = streamTurnEdgeRevisions.get(id) ?? 0;
  const launchBeforeFetch = mcpStartupBeforeSnapshot(id, stateBeforeFetch);
  try {
    // One larger page, so opening a session is a single round trip that then
    // stays still — rather than a small page followed by background growth
    // the reader sees as the transcript shifting seconds after it settled.
    const { session, page } = await fetchConversationSnapshot(queryClient, id, {
      withRetries: (read) => withSnapshotRetries(id, read),
      withDeadline: (read, attempt) => withReadTimeout(read, snapshotLoadDeadlineMs(attempt)),
    });
    if (isConversationDisposed(id)) return;
    const items = page.items;
    const snapshotNativeMessageIds = nativeCompletedMessageIds(items);
    snapshotNativeMessageIds.forEach((messageId) => ignoredNativeMessageIds.add(messageId));

    // The session row's reasoning_effort is the server's truth; the harness
    // catalog only gates whether a control is shown. Read the family from cache
    // so hydration never waits on /v1/harnesses, and keep the server's value
    // when no catalog has loaded yet rather than blanking a real setting.
    const cachedFamily = cachedEffortFamilyForSession(session);
    const canApplyEffort =
      cachedFamily === undefined ? true : supportsEffortControl(session, cachedFamily);
    const effectiveEffort = canApplyEffort ? (session.reasoningEffort ?? null) : null;

    const snapshotBlocks = itemsToBlocks(items);
    // Replay outstanding elicitation prompts from the snapshot.
    // The live SSE stream has no buffer, so a prompt that fired
    // before this chat was opened wouldn't render otherwise.
    const pendingElicitationBlocks = pendingElicitationBlocksFromSnapshot(session);
    const oldestItemId = items[0]?.id ?? null;
    const unsentDraft = hydratePending ? unsentSendToRestore(id, items) : null;
    set((state) => {
      // A live status edge during the fetch is newer than this snapshot, even
      // when a whole turn ran inside the fetch and left the status unchanged.
      const sessionStatus =
        state.sessionStatus !== stateBeforeFetch.sessionStatus ||
        (streamTurnEdgeRevisions.get(id) ?? 0) !== turnEdgesBeforeFetch
          ? state.sessionStatus
          : session.status;
      const currentBlocks = withoutNativePreviews(state.blocks, snapshotNativeMessageIds);
      const bindingPatch = sessionBindingPatch(session, state, launchBeforeFetch);
      const racedOptions = racedNativeModelOptions.get(id);
      const catalogWonBindRace =
        bindingPatch.codexModelOptions.length === 0 && (racedOptions?.length ?? 0) > 0;
      const effectiveBindingPatch = catalogWonBindRace
        ? { ...bindingPatch, codexModelOptions: racedOptions! }
        : bindingPatch;
      const seenItemIds = new Set(
        currentBlocks.map((b) => b.ctx.itemId).filter((iid): iid is string => Boolean(iid)),
      );
      const unique = snapshotBlocks.filter((b) => !b.ctx.itemId || !seenItemIds.has(b.ctx.itemId));
      // Dedupe against any elicitation blocks already produced by
      // the live pump (the snapshot may race ahead of or behind
      // the SSE event — match by elicitationId).
      const seenElicitationIds = new Set(
        currentBlocks
          .filter((b): b is typeof b & { type: "elicitation" } => b.type === "elicitation")
          .map((b) => b.elicitationId),
      );
      const uniquePendingElicitations = pendingElicitationBlocks.filter(
        (b) => b.type !== "elicitation" || !seenElicitationIds.has(b.elicitationId),
      );
      // Synthesize a visible error block when the session failed and no error
      // block was already produced by itemsToBlocks. The `response.error` SSE
      // event is transient (published to the in-memory session stream which
      // has no replay), so clients that connect after the task has already
      // failed never receive it. `last_task_error` on the snapshot is the
      // durable equivalent — use it to ensure the failure reason is always
      // visible on historical load.
      // Pending elicitations land after the historical blocks (and any
      // live blocks the pump already inserted) so the ApprovalCard
      // appears at the bottom of the chat — same position the live
      // stream would have given it.
      // A cold bind prepends the snapshot to whatever the pump already pushed:
      // the entry has no window of its own yet. (The cache-window merge
      // branches that used to live here served the transcript LRU's revisit
      // path, which no longer exists — a revisit finds a live entry and never
      // re-binds.)
      const allBlocks = [
        ...unique,
        ...withoutRebuiltUserInputCards(currentBlocks, unique),
        ...uniquePendingElicitations,
      ];
      const hasErrorBlock = allBlocks.some((b) => b.type === "error");
      // Decide the optimistic user bubbles to render after this bind, and
      // (on cold load) keep the per-conversation stash consistent.
      //
      // Rebind (``hydratePending=false``): the live ``pendingUserMessages``
      // are authoritative. Only durable submission identities may acknowledge
      // shell inputs here; ordinary messages clear via their consumed events.
      //
      // Cold load (``hydratePending=true``): the server's ``pending_inputs``
      // is the source of truth for queued-but-unpersisted messages — replay
      // ALL of it (the viewer's own and collaborators' alike). The only
      // client-side additions are the bubbles ``switchTo`` restored from
      // the stash: own sends whose POST hadn't settled at navigate-away,
      // which the server can't replay because it hasn't been told about
      // them yet. A restored bubble the server turns out to know
      // after all (its record landed while the POST response was still in
      // transit) is dropped in favor of its content-identical
      // ``pending_inputs`` twin: the server entry carries the durable
      // pending id, so the eventual consumed event clears it precisely —
      // keeping both would double-render and strand one of them.
      const toPending = (p: PendingInput): PendingUserMessage => ({
        tempId: p.pendingId,
        content: p.content,
        replayed: true,
        ...(p.createdBy !== undefined ? { author: p.createdBy } : {}),
        ...(p.origin !== undefined ? { origin: p.origin } : {}),
      });
      let candidatePending: PendingUserMessage[];
      if (!hydratePending) {
        candidatePending = state.pendingUserMessages;
      } else {
        const serverPending = (session.pendingInputs ?? []).map(toPending);
        // One-to-one consumption so two identical queued sends still match
        // pairwise. Content (not text) equality so image-only messages
        // correlate too.
        const unmatchedServer = serverPending.map((p) => contentKeyOf(p.content));
        const unknownToServer = state.pendingUserMessages.filter((p) => {
          const i = unmatchedServer.indexOf(contentKeyOf(p.content));
          if (i === -1) return true;
          unmatchedServer.splice(i, 1);
          return false;
        });
        // pending_inputs is FIFO-ordered and sends are serialized through
        // the send chain, so server-known entries precede in-flight ones.
        candidatePending = [...serverPending, ...unknownToServer];
      }
      // Dedupe on a COLD LOAD only: drop any candidate whose message already
      // committed — a snapshot-replayed ghost the server never drained, or a
      // restored stash bubble whose message persisted while the user was
      // away. Without this the bubble double-renders beside the committed
      // item. Native has no id to correlate the POST with the mirrored item,
      // so dedupe by text; the transcript prepends markers/blockquotes,
      // leaving the POSTed text at the end, so match with endsWith.
      // Image-only entries (no text) are kept.
      //
      // A cold bind has no live optimistic bubbles of its own — the entry was
      // just created — so every candidate here comes from the server's
      // `pending_inputs`, and deduping against all committed copies is correct.
      // (The old baseline arithmetic existed only because `switchTo` used to
      // destroy state and restore bubbles from a stash, which could collide
      // with an older identical message in history.)
      const dedupePending = hydratePending && candidatePending.length > 0;
      const committedUserTexts = dedupePending ? committedUserTextsOf(allBlocks) : [];
      const countEndsWith = (texts: string[], suffix: string): number =>
        texts.reduce((n, c) => (c.endsWith(suffix) ? n + 1 : n), 0);
      const snapshotPending: PendingUserMessage[] = dedupePending
        ? candidatePending.filter((p) => {
            const text = messageContentText(p.content);
            if (text === "") return true;
            return countEndsWith(committedUserTexts, text) === 0;
          })
        : candidatePending;
      const syntheticError: ErrorBlock | null =
        session.status === "failed" && session.lastTaskError != null && !hasErrorBlock
          ? {
              type: "error",
              ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "", itemId: null },
              message: session.lastTaskError.message,
              source: "",
              code: session.lastTaskError.code,
              ...structuredErrorFields(session.lastTaskError, session.lastTaskError.agent_name),
            }
          : null;
      return {
        ...effectiveBindingPatch,
        // A failure re-read that landed during the fetch is newer than this snapshot.
        ...(state.failedInputs !== stateBeforeFetch.failedInputs
          ? { failedInputs: state.failedInputs, startupPending: state.startupPending }
          : {}),
        blocks: syntheticError !== null ? [...allBlocks, syntheticError] : allBlocks,
        loadedItemIds: items.map((item) => item.id),
        ...(unsentDraft !== null && state.failedSendDraft === null
          ? { failedSendDraft: unsentDraft }
          : {}),
        ...recoverShellInputs(
          {
            ...state,
            pendingUserMessages: snapshotPending,
            failedSendDraft: state.failedSendDraft ?? unsentDraft,
          },
          allBlocks,
        ),
        loadingConversation: false,
        hasMoreHistory: page.hasMore,
        oldestItemId,
        // The window cursor was reset: void any in-flight loadMoreHistory.
        historyGeneration: state.historyGeneration + 1,
        // The voided page's stale early-return skips its own flag clear.
        loadingMoreHistory: false,
        sessionStatus,
        // Mid-turn first open: the snapshot carries the in-flight turn's
        // `activeResponseId`, and the turn-start `running` edge that would
        // have opened the streaming lifecycle is long gone from the SSE
        // stream. Open it here — mirroring `reconnectStatusPatch` — so the
        // live turn's bubble renders streaming (trace expanded, tool
        // spinners live) instead of prematurely settled and folded.
        ...(session.status === "running" &&
        sessionStatus === "running" &&
        session.activeResponseId != null &&
        state.activeResponse?.responseId !== session.activeResponseId
          ? {
              status: "streaming" as const,
              activeResponse: {
                responseId: session.activeResponseId,
                state: "streaming" as const,
                error: null,
              },
            }
          : {}),
        // Re-show "N background tasks still running" after a reload/navigate-back: the
        // live SSE edge that set this is long gone, so the count rides in on
        // the snapshot (server keeps it sticky past the trailing PTY `idle`).
        backgroundTaskCount: session.backgroundTaskCount ?? 0,
        backgroundTasks: session.backgroundTasks ?? [],
        backgroundAgents: snapshotBackgroundAgents(session),
        blockedOn: null,
        // This conversation's own effective effort, which is what a warm switch
        // back re-projects (it does not re-bind, so it cannot recompute it).
        sessionReasoningEffort: effectiveEffort,
        tokensUsed: session.lastTotalTokens ?? null,
        sessionCostUsd:
          state.sessionCostUsd !== stateBeforeFetch.sessionCostUsd
            ? state.sessionCostUsd
            : session.costHidden
              ? null
              : (session.totalCostUsd ?? state.sessionCostUsd),
        sessionUsageByModel:
          state.sessionUsageByModel !== stateBeforeFetch.sessionUsageByModel
            ? state.sessionUsageByModel
            : session.costHidden
              ? withoutModelCosts(session.usageByModel ?? state.sessionUsageByModel)
              : (session.usageByModel ?? state.sessionUsageByModel),
        todos: (session.todos ?? []) as {
          content: string;
          status: "pending" | "in_progress" | "completed";
          activeForm: string;
        }[],
      };
    });
    if (session.costHidden && queryClient !== null) invalidateAgentCosts(queryClient, true);
    if (session.usageIncluded === false) void hydrateSessionUsage(id);
    racedNativeModelOptions.delete(id);
  } catch (err) {
    if (isConversationDisposed(id)) return;
    set({
      loadingConversation: false,
      conversationLoadError: err instanceof Error ? err : new Error(String(err)),
    });
  }
}

/** Drop per-model USD while keeping token counts, once the server hides cost. */
function withoutModelCosts(
  usageByModel: Record<string, ModelUsage> | null,
): Record<string, ModelUsage> | null {
  if (usageByModel === null) return null;
  return Object.fromEntries(
    Object.entries(usageByModel).map(([model, usage]) => [model, { ...usage, totalCostUsd: null }]),
  );
}

/** Hydrate display-only subtree totals without delaying session reconciliation. */
async function hydrateSessionUsage(id: string): Promise<void> {
  const entry = conversationRegistry.peek(id);
  const before = entry?.getState();
  const controller = before?.abortController;
  if (
    entry === undefined ||
    entry.disposed ||
    before === undefined ||
    controller == null ||
    controller.signal.aborted ||
    sessionUsageHydrations.has(controller)
  ) {
    return;
  }
  sessionUsageHydrations.add(controller);
  if (!settledSessionUsage.has(entry)) {
    firstSessionUsageHydration.set(entry, controller);
    entrySetter(entry)({ sessionUsageLoading: true });
  }
  const revisionsBeforeFetch = sessionUsageRevisions.get(entry) ?? { cost: 0, models: 0 };
  try {
    const usage = await getSessionUsage(id, { signal: controller.signal });
    if (
      usage.id !== id ||
      controller.signal.aborted ||
      conversationRegistry.peek(id) !== entry ||
      entry.getState().abortController !== controller
    ) {
      return;
    }
    if (usage.costHidden && queryClient !== null) invalidateAgentCosts(queryClient, true);
    const revisions = sessionUsageRevisions.get(entry) ?? { cost: 0, models: 0 };
    // A live cost/model update during the read wins independently for each field.
    entrySetter(entry)((state) => ({
      ...(revisions.cost === revisionsBeforeFetch.cost &&
      state.sessionCostUsd === before.sessionCostUsd
        ? {
            sessionCostUsd: usage.costHidden ? null : (usage.totalCostUsd ?? state.sessionCostUsd),
          }
        : {}),
      ...(revisions.models === revisionsBeforeFetch.models &&
      state.sessionUsageByModel === before.sessionUsageByModel
        ? {
            sessionUsageByModel: usage.costHidden
              ? withoutModelCosts(usage.usageByModel ?? state.sessionUsageByModel)
              : (usage.usageByModel ?? state.sessionUsageByModel),
          }
        : {}),
    }));
  } catch {
    // Usage is optional display data; retain known totals or leave them unknown.
  } finally {
    sessionUsageHydrations.delete(controller);
    if (firstSessionUsageHydration.get(entry) === controller) {
      firstSessionUsageHydration.delete(entry);
      if (!controller.signal.aborted) settledSessionUsage.add(entry);
      entrySetter(entry)({ sessionUsageLoading: false });
    }
  }
}

/**
 * Resolve after `ms`, or immediately when `signal` aborts (so switchTo /
 * unmount interrupts a pending reconnect backoff instead of stalling the
 * loop's teardown).
 */
function abortableDelay(ms: number, signal: AbortSignal): Promise<void> {
  return new Promise((resolve) => {
    const onAbort = (): void => {
      clearTimeout(timer);
      signal.removeEventListener("abort", onAbort);
      resolve();
    };
    const timer = setTimeout(() => {
      signal.removeEventListener("abort", onAbort);
      resolve();
    }, ms);
    signal.addEventListener("abort", onAbort, { once: true });
    // Register first, then re-check: an abort that fired before the listener
    // was attached won't dispatch to it, so resolve now if already aborted.
    // (`resolve` is idempotent; this closes any registration-ordering gap.)
    if (signal.aborted) onAbort();
  });
}

/**
 * Drop the ephemeral (un-persisted) streamed blocks ahead of a reconnect.
 *
 * The server replays an in-flight turn's assistant TEXT on reconnect
 * but NOT its committed items — tool calls / completed messages were
 * persisted mid-turn and keep their `itemId`s. Two replay shapes, two
 * drops:
 *
 * - Response-scoped (in-process agents): the replay is a fresh
 *   `response.created` + the joined streamed-so-far text under the same
 *   `responseId`, so the in-flight response's `itemId`-less blocks (its
 *   `response_start` marker and streamed text/reasoning chunks) are
 *   dropped; the replay rebuilds them exactly once. Gated on a
 *   streaming `activeResponse` — without one there is no rid to scope
 *   the drop.
 * - Native live previews (`live:<message_id>` provisional blocks): the
 *   same server replays one cumulative delta, so discard that server's
 *   streamed suffix before appending the replay. After a server restart,
 *   retain the prior server's prefix, which the new process cannot replay.
 *   Committed items remove their previews during snapshot reconciliation.
 *
 * Committed blocks are kept in place so they aren't lost (the replay
 * won't resend them) and dedupe by `itemId` against the live tail.
 * Elicitation and error blocks are itemId-less but NOT part of the
 * text replay (they are never items, and the SSE stream has no
 * elicitation replay), so they're kept too — dropping a pending
 * ApprovalCard here would orphan the parked prompt until a full page
 * refresh.
 */
function markLivePreviewsInterrupted(id: string, set: Setter): void {
  set((state) => {
    if (
      state.conversationId !== id ||
      state.sessionStatus === "failed" ||
      state.activeResponse?.state === "failed" ||
      state.activeResponse?.state === "cancelled" ||
      !state.blocks.some(isLiveProvisionalBlock)
    ) {
      return {};
    }
    const blocks = state.blocks.map((block) =>
      isLiveProvisionalBlock(block) && block.type === "text_done" && !block.previewInterrupted
        ? { ...block, previewInterrupted: true }
        : block,
    );
    return blocks.some((block, index) => block !== state.blocks[index]) ? { blocks } : {};
  });
}

function dropEphemeralInFlightBlocks(
  id: string,
  set: Setter,
  nativePreviewBaselines: ReadonlyMap<string, string> | null = null,
): void {
  set((s) => {
    if (s.conversationId !== id) return {};
    const active = s.activeResponse;
    const rid =
      active !== null && active.state === "streaming" && active.responseId
        ? active.responseId
        : null;
    const kept: AnyBlock[] = [];
    for (const block of s.blocks) {
      if (isLiveProvisionalBlock(block)) {
        const prefix = nativePreviewBaselines?.get(block.ctx.itemId ?? "");
        if (prefix === undefined) continue;
        kept.push(
          block.type === "text_done" && block.fullText !== prefix
            ? { ...block, fullText: prefix, hasCodeBlocks: prefix.includes("```") }
            : block,
        );
      } else if (
        block.type === "elicitation" ||
        block.type === "error" ||
        rid === null ||
        block.ctx.responseId !== rid ||
        Boolean(block.ctx.itemId)
      ) {
        kept.push(block);
      }
    }
    if (kept.length === s.blocks.length && kept.every((block, i) => block === s.blocks[i])) {
      return {};
    }
    return { blocks: kept };
  });
}

/**
 * How many pages `reconcileOnReconnect` will walk backwards looking for
 * overlap with the already-rendered transcript before giving up and
 * re-hydrating the window wholesale. Bounds the per-reconnect fan-out for
 * a very long disconnect gap (the fallback is one initial-window fetch).
 */
const RECONNECT_BACKFILL_MAX_PAGES = 4;

/**
 * Launch stages are not replayed, so a launch last seen in flight takes a snapshot's
 * stage; one that settled unseen starts the runner grace a live `ready` would.
 */
function launchSnapshotPatch(
  session: Session,
  state: Pick<ConversationState, "sandboxStatus" | "sandboxActionDismissed">,
): Partial<
  Pick<ConversationState, "sandboxStatus" | "sandboxActionDismissed" | "runnerLaunchedAt">
> {
  if (state.sandboxStatus === null || state.sandboxStatus.stage === "failed") return {};
  const sandboxStatus = session.sandboxStatus ?? null;
  // A snapshot that shows the launch moved on ends the dismissal of its last warning.
  const sandboxActionDismissed =
    sandboxStatus?.stage === "action_required" ? state.sandboxActionDismissed : null;
  return sandboxStatus === null
    ? { sandboxStatus, sandboxActionDismissed, runnerLaunchedAt: Date.now() }
    : { sandboxStatus, sandboxActionDismissed };
}

/**
 * Session-snapshot state every reconnect path recovers: `sessionStatus`,
 * token/context/cost counters, the MCP startup band, and — when the turn
 * ended during the gap —
 * the terminal `activeResponse` transition the missed `session.status`
 * event would have applied, so "Working…" clears. `settleTurn: false` leaves
 * the turn lifecycle (`sessionStatus`, `activeResponse`, `status`, latch) alone.
 *
 * The inverse also matters: when the snapshot shows a turn STILL running and
 * carries its in-flight `activeResponseId`, reopen the streaming
 * `activeResponse`. The SSE stream is snapshot + live tail with no replay, so
 * the turn-start `running` edge that originally opened it is never re-sent —
 * without this, a client connecting mid-turn (reconnect, or first open of an
 * already-running native session) would leave the turn's bubble non-streaming
 * and its tool cards static for the rest of the turn.
 */
function reconnectStatusPatch(
  session: Session,
  s: ChatState,
  launchBeforeFetch: ConversationState["mcpStartupLaunch"] | undefined,
  latchBeforeFetch: SendLatchEvidence,
  settleTurn = true,
): Partial<ChatState> {
  const patch: Partial<ChatState> = {
    ...mcpStartupSnapshotPatch(session, s, launchBeforeFetch),
    ...launchSnapshotPatch(session, s),
    // A `session.model` missed in the gap would otherwise hold a first
    // message on `waitForInitialDispatch` until its deadline.
    ...snapshotModelPatch(session, s),
    // A launch that failed during the gap still shows what it never delivered.
    failedInputs: session.failedInputs ?? [],
  };
  // Recover the background-shell tally across the gap too, so the spinner
  // returns to "N background tasks still running" rather than vanishing on reconnect.
  patch.backgroundTaskCount = session.backgroundTaskCount ?? 0;
  patch.backgroundTasks = session.backgroundTasks ?? [];
  patch.backgroundAgents = snapshotBackgroundAgents(session);
  if (session.contextWindow != null) patch.contextWindow = session.contextWindow;
  if (session.lastTotalTokens != null) patch.tokensUsed = session.lastTotalTokens;
  if (session.costHidden) {
    if (queryClient !== null) invalidateAgentCosts(queryClient, true);
    patch.sessionCostUsd = null;
    patch.sessionUsageByModel = withoutModelCosts(session.usageByModel ?? s.sessionUsageByModel);
  } else {
    if (session.totalCostUsd != null) patch.sessionCostUsd = session.totalCostUsd;
    if (session.usageByModel != null) patch.sessionUsageByModel = session.usageByModel;
  }
  if (!settleTurn) return patch;
  patch.sessionStatus = session.status;
  // A turn settled while the stream was away, or replaced by a later one, ends the stop.
  // A stop this snapshot can't tie to its turn ends too, but it may never have landed.
  const superseded =
    session.status === "running" && supersedesPendingStop(session.id, session.activeResponseId);
  const stopTurnUnknown =
    session.status === "running" &&
    !superseded &&
    pendingStopTurnUnknown(session.id, session.activeResponseId);
  if (endsTurn(session.status) || stopTurnUnknown || superseded) {
    patch.stopRequested = false;
    cancelPendingInterrupt(session.id);
    if (stopTurnUnknown) toast.info(UNCONFIRMED_STOP_NOTICE);
  }
  // `waiting` is a TURN-END snapshot (the turn finished; only background work
  // outlives it), so it settles the local send lifecycle like `idle` — it must
  // NOT reopen a streaming response. The server keeps `active_response_id`
  // populated across `waiting` (it only pops on idle/failed), so grouping
  // `waiting` with `running` below would re-open "streaming" on a reload/
  // reconnect and strand the composer on the "(queued)" placeholder — re-queuing
  // sends, the exact behavior this fix removes. `sessionStatus` stays `waiting`
  // and `backgroundTaskCount` is recovered above, so the spinner survives.
  const snapshotEnded = session.status === "idle" || session.status === "failed";
  if (snapshotEnded && s.activeResponse?.state === "streaming") {
    patch.activeResponse = {
      ...s.activeResponse,
      state: session.status === "failed" ? "failed" : "completed",
      error: null,
      completedAt: Date.now(),
    };
    patch.status = "idle";
  } else if (snapshotEnded && latchedTurnSeenBefore(latchBeforeFetch, s)) {
    patch.status = "idle";
    patch.sendLatchedAt = null;
    patch.sendLatchSeenRunning = null;
  } else if (session.status === "waiting") {
    // Turn ended, background work remains. Finalize a still-streaming response
    // and free the local send lifecycle so the composer dispatches a new turn.
    if (s.activeResponse?.state === "streaming") {
      patch.activeResponse = {
        ...s.activeResponse,
        state: "completed",
        error: null,
        completedAt: Date.now(),
      };
    }
    patch.status = "idle";
  } else if (
    session.status === "running" &&
    session.activeResponseId != null &&
    (s.activeResponse?.responseId !== session.activeResponseId || isStaleCompletedResponse(s))
  ) {
    // Mid-turn (re)connect: reopen the streaming lifecycle from the snapshot.
    // A stale completion of this same id must not suppress a continuing turn;
    // leave a locally cancelled response with the same id untouched.
    patch.activeResponse = {
      responseId: session.activeResponseId,
      state: "streaming",
      error: null,
    };
    patch.status = "streaming";
  }
  return patch;
}

type SendLatchEvidence = Pick<ChatState, "status" | "sendLatchedAt" | "sendLatchSeenRunning">;

/**
 * Whether the send latch held when a snapshot read began had already seen its
 * turn start and still holds, so the snapshot's turn end is that turn's end.
 */
function latchedTurnSeenBefore(before: SendLatchEvidence, s: SendLatchEvidence): boolean {
  return (
    before.status === "streaming" &&
    before.sendLatchedAt !== null &&
    before.sendLatchSeenRunning === before.sendLatchedAt &&
    s.status === "streaming" &&
    s.sendLatchedAt === before.sendLatchedAt
  );
}

/**
 * Re-read only a launch's stage, on screen or not. Live events that leave the launch
 * alone can't void the read; a launch update that lands during it wins instead.
 */
async function reconcileLaunchStatus(id: string, set: Setter, get: Getter): Promise<void> {
  const before = get().sandboxStatus;
  let session: Session;
  try {
    session = await getSessionSlim(id);
  } catch {
    return;
  }
  if (isConversationDisposed(id)) return;
  set((s) => (s.sandboxStatus === before ? launchSnapshotPatch(session, s) : {}));
}

/** Launch-stage events applied per live conversation; see {@link captureLaunchStatus}. */
const launchStatusRevisions = new WeakMap<ConversationEntry, number>();

function launchStatusRevision(entry: ConversationEntry): number {
  return launchStatusRevisions.get(entry) ?? 0;
}

/**
 * Capture a conversation's launch stage before a request that starts a sandbox launch.
 *
 * Returns a function that shows the stage the request's response reports. A move
 * runs on the replica its sandbox connects to, so the launch's early events may
 * never reach this page's stream, which doesn't replay them. A launch event that
 * lands after the capture is newer, and wins.
 */
export function captureLaunchStatus(conversationId: string): (session: Session) => void {
  const entry = conversationRegistry.peek(conversationId);
  const revision = entry === undefined ? undefined : launchStatusRevision(entry);
  const before = setterForState(conversationId)?.sandboxStatus;
  return (session) => {
    const status = session.sandboxStatus;
    const state = setterForState(conversationId);
    if (status == null || state === null || entry === undefined) return;
    // A launch that moved on and back (provisioning, then ready) leaves the same
    // stage behind, so the count of launch events is compared too.
    if (conversationRegistry.peek(conversationId) !== entry) return;
    if (launchStatusRevision(entry) !== revision || state.sandboxStatus !== before) return;
    handleSessionEvent(
      {
        type: "session_sandbox_status",
        conversationId,
        stage: status.stage,
        error: status.error ?? null,
        provider: status.provider ?? undefined,
        details: status.details ?? null,
      },
      conversationId,
    );
  };
}

/** How a status reconcile hands a stream that missed events to the reconnect backfill. */
interface MissedEventRecovery {
  /** Abort the connected stream attempt; false when none is connected. */
  recycleStream: () => boolean;
  /** Sends already recycled for, so a server that forgot one recycles only once. */
  revealedPendingIds: Set<string>;
  /** Ended turns already recycled for; a later tick settles them from the snapshot. */
  recycledTurnKeys: Set<string>;
  /** The latest reconnect backfill failed a read, so status reconciles retry it. */
  backfillOwed: boolean;
  /** Run the reconnect backfill, with or without its status patch, recording `backfillOwed`. */
  backfill: (settleStatus: boolean) => Promise<void>;
}

/**
 * Reconcile the visible conversation's lifecycle from its persisted snapshot.
 *
 * A stream pump can keep receiving heartbeats while missing a lifecycle event.
 * Periodically re-read durable status, discarding a snapshot if any semantic
 * stream event arrives during the fetch. A snapshot that shows the visible turn
 * idle or failed, or no longer queues a posted send still pending here, proves
 * the stream also missed that turn's items, so the stream is recycled once for
 * the reconnect backfill instead. A failed backfill is retried on this cadence until one lands.
 */
async function reconcileActiveSessionStatus(
  id: string,
  controller: AbortController,
  set: Setter,
  get: Getter,
  recovery: MissedEventRecovery,
): Promise<void> {
  if (
    queryClient === null ||
    controller.signal.aborted ||
    conversationRegistry.getActive()?.id !== id ||
    get().abortController !== controller
  ) {
    return;
  }
  const stateBeforeFetch = get();
  const revisionBeforeFetch = streamEventRevisions.get(id) ?? 0;
  const snapshotController = new AbortController();
  const abortSnapshot = () => snapshotController.abort();
  controller.signal.addEventListener("abort", abortSnapshot, { once: true });
  const snapshotTimeout = window.setTimeout(
    abortSnapshot,
    ACTIVE_SESSION_STATUS_RECONCILE_TIMEOUT_MS,
  );
  let session: Session;
  try {
    // This read must not join the shared React Query request: an older request
    // could have started before the live event this reconciliation follows.
    session = await getSessionSlim(id, { signal: snapshotController.signal });
  } catch {
    return;
  } finally {
    window.clearTimeout(snapshotTimeout);
    controller.signal.removeEventListener("abort", abortSnapshot);
  }
  const current = get();
  if (
    controller.signal.aborted ||
    isConversationDisposed(id) ||
    conversationRegistry.getActive()?.id !== id ||
    get().abortController !== controller ||
    (streamEventRevisions.get(id) ?? 0) !== revisionBeforeFetch ||
    current.sessionStatus !== stateBeforeFetch.sessionStatus ||
    current.status !== stateBeforeFetch.status ||
    current.activeResponse !== stateBeforeFetch.activeResponse ||
    current.backgroundTaskCount !== stateBeforeFetch.backgroundTaskCount ||
    current.backgroundTasks !== stateBeforeFetch.backgroundTasks ||
    current.mcpStartup !== stateBeforeFetch.mcpStartup ||
    current.contextWindow !== stateBeforeFetch.contextWindow ||
    current.tokensUsed !== stateBeforeFetch.tokensUsed ||
    current.sessionCostUsd !== stateBeforeFetch.sessionCostUsd ||
    current.sessionUsageByModel !== stateBeforeFetch.sessionUsageByModel
  ) {
    return;
  }
  const queuedPendingIds = new Set((session.pendingInputs ?? []).map((p) => p.pendingId));
  // A send the client already settled during the read is not missing.
  const stillPendingIds = new Set(current.pendingUserMessages.map((p) => p.pendingId));
  const consumedPendingIds = stateBeforeFetch.pendingUserMessages.flatMap((p) =>
    p.posted &&
    p.pendingId &&
    stillPendingIds.has(p.pendingId) &&
    !queuedPendingIds.has(p.pendingId) &&
    !recovery.revealedPendingIds.has(p.pendingId)
      ? [p.pendingId]
      : [],
  );
  const turnSeenRunning =
    current.activeResponse?.state === "streaming" ||
    latchedTurnSeenBefore(stateBeforeFetch, current);
  // A `waiting` turn can still be live, parked on async work, so it never recycles.
  const turnEnded = turnSeenRunning && (session.status === "idle" || session.status === "failed");
  const turnKey =
    current.activeResponse?.state === "streaming"
      ? current.activeResponse.responseId
      : `latch:${current.sendLatchedAt}`;
  const recycleForTurn = turnEnded && !recovery.recycledTurnKeys.has(turnKey);
  // Skip the patch: the reconnect drops in-flight blocks, then its backfill settles status.
  if ((recycleForTurn || consumedPendingIds.length > 0) && recovery.recycleStream()) {
    if (recycleForTurn) recovery.recycledTurnKeys.add(turnKey);
    for (const pendingId of consumedPendingIds) recovery.revealedPendingIds.add(pendingId);
    return;
  }
  set((s) => {
    const patch = reconnectStatusPatch(
      session,
      s,
      stateBeforeFetch.mcpStartupLaunch,
      stateBeforeFetch,
    );
    const blocks = snapshotCompactionSpinners(s.blocks, s.activeResponse, patch.activeResponse);
    return blocks === null ? patch : { ...patch, blocks };
  });
  if (session.usageIncluded === false) void hydrateSessionUsage(id);
  if (
    recovery.backfillOwed ||
    get().blocks.some(
      (block) =>
        isLiveProvisionalBlock(block) && block.type === "text_done" && block.previewInterrupted,
    )
  ) {
    // Retry a failed or missed final-item backfill on the existing status-reconcile
    // cadence. This guarded snapshot settled status; the retry's later read must not.
    await recovery.backfill(false);
  }
}

/**
 * Reconcile rendered ApprovalCards against a reconnect snapshot's
 * pending-elicitation list.
 *
 * Elicitations are keyed by `elicitationId`, never `itemId` (they are
 * not persisted items), so the reconnect item backfill can't recover
 * them — and the SSE stream has no elicitation replay, so a prompt
 * whose `response.elicitation_request` fired into the dead socket
 * would otherwise stay invisible until a page refresh. The snapshot's
 * `pending_elicitations` (served from the server's in-memory index) is
 * the source of truth for what is still parked. Three reconciliations:
 *
 * - A prompt in the snapshot with no rendered card → append a fresh
 *   pending card (it fired during the gap).
 * - A rendered pending card absent from the snapshot → flip to
 *   "Resolved elsewhere" (it was answered during the gap), mirroring
 *   the missed `response.elicitation_resolved` event.
 * - A rendered auto-resolved or answered card present in the snapshot
 *   → flip back to pending in place (the prompt re-parked after its
 *   deferred clear fired, or the answer never reached the waiting
 *   hook), so the user can still answer it. See
 *   `isRevivableElicitation`, rebuilt from the snapshot's request. A
 *   resolution event or newer answer since the capture means the
 *   snapshot may predate it, so that card stays.
 *
 * The two flips are restricted to cards captured in the `preGap*` sets
 * — cards the caller saw BEFORE fetching the snapshot. Cards the live
 * pump adds or resolves while the fetch is in flight are newer than
 * the snapshot and must not be rewound by its stale view.
 *
 * Returns the patched block list, or `null` when nothing changed.
 */
function reconcileElicitationBlocks(
  blocks: AnyBlock[],
  snapshotPending: AnyBlock[],
  preGapPendingIds: Set<string>,
  preGapRevivable: Map<string, number>,
  preGapCards: Map<string, ElicitationBlock>,
  conversationId: string,
): AnyBlock[] | null {
  const pendingNow = new Set(
    snapshotPending
      .filter((b): b is ElicitationBlock => b.type === "elicitation")
      .map((b) => b.elicitationId),
  );
  let changed = false;
  const renderedIds = new Set<string>();
  const patched = blocks.map((b) => {
    if (b.type !== "elicitation") return b;
    renderedIds.add(b.elicitationId);
    const currentDelivery = snapshotPending.find(
      (candidate): candidate is ElicitationBlock =>
        candidate.type === "elicitation" && candidate.elicitationId === b.elicitationId,
    );
    if (b.nativeDelivery && preGapCards.get(b.elicitationId) !== b) return b;
    if (
      currentDelivery?.nativeDelivery &&
      !b.nativeDeliveryResolved &&
      (b.status === "pending" || b.response?.action === "auto_resolved")
    ) {
      changed = true;
      return { ...currentDelivery, ctx: b.ctx };
    }
    if (
      currentDelivery !== undefined &&
      !b.nativeDelivery &&
      preGapCards.get(b.elicitationId) === b &&
      currentDelivery.codexCommand?.requestFingerprint &&
      currentDelivery.codexCommand.requestFingerprint !== b.codexCommand?.requestFingerprint
    ) {
      // A reused id now carries a different Codex command request.
      changed = true;
      return { ...currentDelivery, ctx: b.ctx };
    }
    if (
      b.status === "pending" &&
      preGapPendingIds.has(b.elicitationId) &&
      !pendingNow.has(b.elicitationId)
    ) {
      changed = true;
      const updated: ElicitationBlock = {
        ...b,
        status: "responded",
        response: { action: "auto_resolved" },
      };
      return updated;
    }
    if (
      currentDelivery !== undefined &&
      isRevivableElicitation(b) &&
      preGapRevivable.get(b.elicitationId) ===
        elicitationVerdictRevision(conversationId, b.elicitationId)
    ) {
      // Rebuilt from the snapshot: a recurring id can carry a different request.
      changed = true;
      return { ...currentDelivery, ctx: b.ctx };
    }
    return b;
  });
  // Gap-fired prompts land at the bottom of the chat — the same
  // position the live stream would have given them.
  const missing = snapshotPending.filter(
    (b) => b.type === "elicitation" && !renderedIds.has(b.elicitationId),
  );
  if (missing.length === 0 && !changed) return null;
  return [...patched, ...missing];
}

/**
 * Drop live question / plan cards that history has already rebuilt.
 *
 * An answered card stays in the block list, and history hydration
 * reconstructs the same card from the persisted tool call once its
 * result lands — so a merge that pulls fresh items in alongside the
 * live tail would show the exchange twice. The two copies carry
 * different elicitation ids (the live one is minted per prompt and
 * never persisted), so they pair on what was asked instead. Only
 * answered cards are dropped: a still-parked prompt is the one the
 * user can act on, and no persisted item can rebuild it.
 *
 * @param liveBlocks - Blocks the live pump produced.
 * @param historyBlocks - Blocks translated from persisted items.
 * @returns `liveBlocks` without the copies history now carries.
 */
function withoutRebuiltUserInputCards(
  liveBlocks: AnyBlock[],
  historyBlocks: AnyBlock[],
): AnyBlock[] {
  const rebuilt = new Set<string>();
  for (const b of historyBlocks) {
    if (b.type !== "elicitation") continue;
    const key = userInputElicitationKey(b);
    if (key !== null) rebuilt.add(key);
  }
  if (rebuilt.size === 0) return liveBlocks;
  return liveBlocks.filter((b) => {
    if (b.type !== "elicitation" || b.status !== "responded") return true;
    const key = userInputElicitationKey(b);
    return key === null || !rebuilt.has(key);
  });
}

/**
 * Snapshot the ids of currently rendered elicitation cards, split by
 * answerable state, BEFORE a snapshot fetch. `pending` cards are
 * eligible for the gap-resolved flip; `revivable` cards, mapped to their
 * verdict revision, are eligible for the re-parked revival. See
 * `reconcileElicitationBlocks` for why eligibility is captured ahead
 * of the fetch.
 */
function captureElicitationIdsByStatus(
  blocks: AnyBlock[],
  conversationId: string,
): {
  pending: Set<string>;
  revivable: Map<string, number>;
  cards: Map<string, ElicitationBlock>;
} {
  const cards = new Map<string, ElicitationBlock>();
  const pending = new Set<string>();
  const revivable = new Map<string, number>();
  for (const b of blocks) {
    if (b.type !== "elicitation") continue;
    cards.set(b.elicitationId, b);
    if (b.status === "pending") pending.add(b.elicitationId);
    else if (isRevivableElicitation(b)) {
      revivable.set(b.elicitationId, elicitationVerdictRevision(conversationId, b.elicitationId));
    }
  }
  return { pending, revivable, cards };
}

function blockWallClockS(block: AnyBlock): number | undefined {
  return block.ctx.createdAtS ?? block.ctx.clientCreatedAtS;
}

/** Merge preserved itemless history back into a freshly loaded item window. */
function mergeReconnectWindow(windowBlocks: AnyBlock[], tail: AnyBlock[]): AnyBlock[] {
  const anchored: AnyBlock[] = [];
  const liveTail: AnyBlock[] = [];
  for (const block of tail) {
    if (
      block.ctx.itemId === null &&
      (block.type === "elicitation" || block.type === "error") &&
      blockWallClockS(block) !== undefined
    ) {
      anchored.push(block);
    } else {
      liveTail.push(block);
    }
  }

  const merged = [...windowBlocks];
  for (const block of anchored) {
    const createdAtS = blockWallClockS(block)!;
    const insertAt = merged.findIndex((candidate) => {
      const candidateCreatedAtS = blockWallClockS(candidate);
      return candidateCreatedAtS !== undefined && candidateCreatedAtS > createdAtS;
    });
    if (insertAt === -1) merged.push(block);
    else merged.splice(insertAt, 0, block);
  }
  return [...merged, ...liveTail];
}

/**
 * Reconnect fallback when the disconnect gap outran the incremental
 * backfill cap: replace the history window wholesale from one fresh window
 * fetch, exactly as a cold bind does — same size, same single round trip.
 * The reader did not ask for this either (it fires off a dropped stream), so
 * paging it in over several requests would shift the transcript under them
 * for the same reason opening a session used to. Pre-gap blocks are
 * dropped (the fresh window re-covers the newest items; older turns stay
 * reachable via scroll-up, since `oldestItemId` / `hasMoreHistory` are
 * reset alongside) while the live tail the reconnected pump has already
 * delivered — newly committed items plus the active turn's replayed
 * in-flight ephemera — is kept after the window. Itemless elicitation/error
 * blocks cannot be recreated by the fetch, but they may be older than the
 * fresh items, so wall-clock-stamped ones are merged back chronologically
 * instead of blindly appended. Elicitation cards are then reconciled against
 * the snapshot's pending list (see `reconcileElicitationBlocks`).
 */
async function rehydrateWindowOnReconnect(
  id: string,
  session: Session,
  preGapIds: Set<string>,
  preGapElicitations: ReturnType<typeof captureElicitationIdsByStatus>,
  set: Setter,
  get: Getter,
  ignoredNativeMessageIds: Set<string>,
  statusPatchFor: (s: ChatState) => Partial<ChatState>,
): Promise<ReconnectBackfill> {
  // Pinned at entry (still the caller's generation — its guards just passed).
  const generation = get().historyGeneration;
  let fresh: SessionItemsPage;
  try {
    fresh = await withReadTimeout((signal) =>
      fetchSessionItemsPage(id, { limit: INITIAL_WINDOW_ITEMS, signal }),
    );
  } catch {
    return "failed";
  }
  if (isConversationDisposed(id) || get().historyGeneration !== generation) return "skipped";
  const snapshotNativeMessageIds = nativeCompletedMessageIds(fresh.items);
  snapshotNativeMessageIds.forEach((messageId) => ignoredNativeMessageIds.add(messageId));
  const freshBlocks = itemsToBlocks(fresh.items);
  const snapshotPending = pendingElicitationBlocksFromSnapshot(session);
  const freshItemIds = new Set(fresh.items.map((it) => it.id));
  const gapUserTexts = committedUserTextsOf(
    freshBlocks.filter((b) => b.ctx.itemId && !preGapIds.has(b.ctx.itemId)),
  );
  set((s) => {
    const rid = s.activeResponse?.state === "streaming" ? s.activeResponse.responseId : null;
    const currentBlocks = withoutDeliveredSendFailureCards(
      withoutNativePreviews(s.blocks, snapshotNativeMessageIds),
      freshItemIds,
      gapUserTexts,
      session,
    );
    const tail = currentBlocks.filter((b) => {
      if (b.ctx.itemId) return !preGapIds.has(b.ctx.itemId);
      // Elicitation/error blocks aren't items, so the fresh fetch can't recreate them.
      if (b.type === "elicitation" || b.type === "error") return true;
      return rid !== null && b.ctx.responseId === rid;
    });
    const tailIds = new Set(
      tail.map((b) => b.ctx.itemId).filter((iid): iid is string => Boolean(iid)),
    );
    const windowBlocks = freshBlocks.filter((b) => !b.ctx.itemId || !tailIds.has(b.ctx.itemId));
    const merged = mergeReconnectWindow(
      windowBlocks,
      withoutRebuiltUserInputCards(tail, windowBlocks),
    );
    const statusPatch = statusPatchFor(s);
    const blocks =
      reconcileElicitationBlocks(
        merged,
        snapshotPending,
        preGapElicitations.pending,
        preGapElicitations.revivable,
        preGapElicitations.cards,
        id,
      ) ?? merged;
    return {
      ...statusPatch,
      // Same persisted-item evidence as the reconnect path: a rehydrated item
      // can be a send whose POST died in the gap.
      ...reconcileSendDraftWithSnapshot(s, freshItemIds, session),
      ...recoverShellInputs(s, freshBlocks),
      blocks:
        snapshotCompactionSpinners(blocks, s.activeResponse, statusPatch.activeResponse) ?? blocks,
      loadedItemIds: fresh.items.map((item) => item.id),
      hasMoreHistory: fresh.hasMore,
      oldestItemId: fresh.items[0]?.id ?? null,
      loadingMoreHistory: false,
      // The window cursor was reset: void any in-flight loadMoreHistory.
      historyGeneration: s.historyGeneration + 1,
    };
  });
  if (session.usageIncluded === false) void hydrateSessionUsage(id);
  queueAnsweredElicitationRechecks(id, snapshotPending, get().blocks);
  return "applied";
}

/** A tool call or result's identity within its turn, e.g. ``resp_1/result/call_9``. */
function toolBlockKey(responseId: string, kind: "call" | "result", callId: string): string {
  return `${responseId}/${kind}/${callId}`;
}

/**
 * Keys of the tool calls and results already on screen. The stream names tool
 * items by provisional ids, so their saved copies can't be matched by item id.
 */
function shownToolBlockKeys(blocks: AnyBlock[]): Set<string> {
  const keys = new Set<string>();
  for (const block of blocks) {
    if (block.type === "tool_group") {
      for (const execution of block.executions) {
        if (execution.callId)
          keys.add(toolBlockKey(block.ctx.responseId, "call", execution.callId));
      }
    } else if (block.type === "tool_result" && block.callId) {
      keys.add(toolBlockKey(block.ctx.responseId, "result", block.callId));
    }
  }
  return keys;
}

/** Whether saved tool *block* repeats a call or result in *shown*, from {@link shownToolBlockKeys}. */
function repeatsShownToolBlock(block: AnyBlock, shown: Set<string>): boolean {
  const { responseId } = block.ctx;
  if (block.type === "tool_group") {
    return (
      block.executions.length > 0 &&
      block.executions.every(
        (execution) =>
          Boolean(execution.callId) &&
          shown.has(toolBlockKey(responseId, "call", execution.callId)),
      )
    );
  }
  if (block.type === "tool_result" && block.callId) {
    return shown.has(toolBlockKey(responseId, "result", block.callId));
  }
  return false;
}

/** A reconnect backfill's outcome; only a failed read leaves history owed. */
type ReconnectBackfill = "applied" | "failed" | "skipped";

/**
 * Reconcile committed state after a reconnect.
 *
 * Re-fetches the session snapshot + the most-recent items pages and splices
 * in any committed items the live tail can't resupply — items that
 * committed during the disconnect gap, whose stream events fired into a
 * dead socket. Pages backwards (newest-first) until a fetched page overlaps
 * an already-rendered item — or the conversation start — so a gap longer
 * than one page can't leave an unreachable hole between the window and the
 * live tail; if `RECONNECT_BACKFILL_MAX_PAGES` is hit without overlap, the
 * window is re-hydrated wholesale instead (see
 * `rehydrateWindowOnReconnect`). Dedupes by `itemId` (tool calls and results
 * also by turn and call id) and runs concurrently
 * with the live pump — the same race-safe "stream-then-snapshot" shape
 * `bindStream` uses, so a turn that completes between the fetch and the
 * reopen is still caught by one or the other.
 *
 * Also recovers the working-indicator state (`sessionStatus` /
 * `activeResponse`) from the snapshot so a gap-completed turn doesn't leave
 * the spinner stuck, and reconciles ApprovalCards against the snapshot's
 * `pending_elicitations` (see `reconcileElicitationBlocks`) — elicitations
 * are not items, so the item backfill can't recover prompts that fired or
 * resolved while the socket was dead. The backfill path leaves history-window
 * state (`hasMoreHistory` / `oldestItemId`) untouched — a reconnect is not a
 * re-hydrate. Swallows fetch errors, resolving "failed" so the caller can
 * retry. All writes are `historyGeneration`-guarded so a window reset
 * mid-fetch voids them. `settleStatus: false` skips the status patch; a live
 * turn edge or send latch change during the reads skips only its turn lifecycle.
 */
async function reconcileOnReconnect(
  id: string,
  set: Setter,
  get: Getter,
  ignoredNativeMessageIds: Set<string> = new Set<string>(),
  settleStatus = true,
): Promise<ReconnectBackfill> {
  if (queryClient === null) return "skipped";
  const stateBeforeFetch = get();
  const launchBeforeFetch = mcpStartupBeforeSnapshot(id, stateBeforeFetch);
  const turnEdgesBeforeFetch = streamTurnEdgeRevisions.get(id) ?? 0;
  // Captured before any await: the ids rendered BEFORE the gap. The overlap
  // check below must not be satisfied by items the reconnected pump appends
  // while we fetch — those are at the new end of the transcript, not proof
  // the fetched window reaches back to the pre-gap one.
  const preGapIds = new Set(
    get()
      .blocks.map((b) => b.ctx.itemId)
      .filter((iid): iid is string => Boolean(iid)),
  );
  // Same pre-gap capture for elicitation cards: only cards rendered
  // before the snapshot fetch are eligible for its flips — see
  // `reconcileElicitationBlocks`.
  const preGapElicitations = captureElicitationIdsByStatus(get().blocks, id);
  // A window reset mid-fetch (A→B→A revisit, rebind) defeats the id check alone.
  const generation = get().historyGeneration;
  const stale = (): boolean => isConversationDisposed(id) || get().historyGeneration !== generation;
  let session: Session;
  let page: SessionItemsPage;
  const client = queryClient;
  try {
    [session, page] = await Promise.all([
      // Read fresh rather than join the shared ["session", id] request: one
      // started before an answered card's verdict POST returned can still list
      // that prompt as pending, and the reconcile would reopen the card.
      withReadTimeout((signal) => getSessionSlim(id, { signal })).then((fresh) => {
        client.setQueryData(["session", id], fresh);
        return fresh;
      }),
      withReadTimeout((signal) => fetchSessionItemsPage(id, { signal })),
    ]);
  } catch {
    return "failed";
  }
  if (stale()) return "skipped";
  // A live turn edge or send latch change during these reads owns the turn lifecycle.
  const statusPatchFor = (s: ChatState): Partial<ChatState> =>
    settleStatus
      ? reconnectStatusPatch(
          session,
          s,
          launchBeforeFetch,
          stateBeforeFetch,
          (streamTurnEdgeRevisions.get(id) ?? 0) === turnEdgesBeforeFetch &&
            s.sendLatchedAt === stateBeforeFetch.sendLatchedAt &&
            s.sendLatchSeenRunning === stateBeforeFetch.sendLatchSeenRunning,
        )
      : {};

  // Page backwards until the fetched window reaches the pre-gap transcript
  // or the conversation start. A single newest page is not enough: a gap
  // longer than one page would otherwise leave items no code path can ever
  // fetch (loadMoreHistory only pages older than the pre-gap window top).
  let items = page.items;
  let hasMore = page.hasMore;
  let covered = !hasMore || items.some((it) => preGapIds.has(it.id));
  // Each page starts before the cursor returned by the prior page.
  /* oxlint-disable no-await-in-loop */
  for (let fetched = 1; !covered && fetched < RECONNECT_BACKFILL_MAX_PAGES; fetched += 1) {
    const cursor = items[0]?.id;
    if (!cursor) break;
    let older: SessionItemsPage;
    try {
      older = await withReadTimeout((signal) =>
        fetchSessionItemsPage(id, { olderThan: cursor, signal }),
      );
    } catch (error) {
      // A cursor whose item was deleted can never be paged past. Stop the
      // backfill with the gap still uncovered so the full rehydrate below
      // runs, instead of leaving items no path can fetch.
      if (isStaleCursorError(error)) break;
      return "failed";
    }
    if (stale()) return "skipped";
    items = [...older.items, ...items];
    hasMore = older.hasMore;
    covered = !hasMore || older.items.some((it) => preGapIds.has(it.id));
    if (older.items.length === 0) break; // no progress; avoid refetching the same cursor
  }
  /* oxlint-enable no-await-in-loop */
  const snapshotNativeMessageIds = nativeCompletedMessageIds(items);
  snapshotNativeMessageIds.forEach((messageId) => ignoredNativeMessageIds.add(messageId));
  if (!covered) {
    return rehydrateWindowOnReconnect(
      id,
      session,
      preGapIds,
      preGapElicitations,
      set,
      get,
      ignoredNativeMessageIds,
      statusPatchFor,
    );
  }

  const snapshotBlocks = itemsToBlocks(items);
  const snapshotPending = pendingElicitationBlocksFromSnapshot(session);
  const snapshotItemIds = new Set(items.map((it) => it.id));
  set((s) => {
    const currentBlocks = withoutNativePreviews(s.blocks, snapshotNativeMessageIds);
    const seen = new Set(
      currentBlocks.map((b) => b.ctx.itemId).filter((iid): iid is string => Boolean(iid)),
    );
    const shownTools = shownToolBlockKeys(currentBlocks);
    const unseen = snapshotBlocks.filter(
      (b) => b.ctx.itemId && !seen.has(b.ctx.itemId) && !repeatsShownToolBlock(b, shownTools),
    );
    const reconciledBlocks =
      s.isNativeTerminalSession && unseen.some((b) => b.type === "text_done" && b.ctx.itemId)
        ? withoutInterruptedNativePreviews(currentBlocks, ignoredNativeMessageIds)
        : currentBlocks;
    const shellSettlement = recoverShellInputs(s, snapshotBlocks);
    // Live items older than the page were never fetched; fold them in first so the page lands
    // after them. Newer live items stay last at render.
    const pageStart = currentBlocks.findIndex((block) =>
      itemIdsShownBy(block).some((itemId) => snapshotItemIds.has(itemId)),
    );
    const heldItemIds = orderedTranscriptItemIds(
      s.loadedItemIds,
      currentBlocks.slice(0, Math.max(pageStart, 0)),
    );
    const patch: Partial<ChatState> = {
      ...statusPatchFor(s),
      loadedItemIds: mergeLoadedItemIds(
        heldItemIds,
        items.map((item) => item.id),
        "newer",
      ),
      // A gap-committed item can be a send whose POST died in the gap: it
      // retracts the draft, or marks it refused when the snapshot says the
      // runner rejected the forward (see `reconcileSendDraftWithSnapshot`).
      ...reconcileSendDraftWithSnapshot(s, snapshotItemIds, session),
      ...shellSettlement,
    };
    // `session.input.consumed` is not replayed, so recovered user blocks are
    // the durable equivalent of its FIFO acknowledgement. A message no human
    // typed (a /loop run) settles its own replayed entry, never the FIFO head.
    let pending = shellSettlement.pendingUserMessages;
    for (const block of unseen) {
      if (block.type !== "user_message" || isSystemUserContent(block.content)) continue;
      if (block.origin === undefined) {
        const humanIndex = pending.findIndex((p) => p.origin === undefined);
        if (humanIndex !== -1) {
          pending = pending.filter((_, index) => index !== humanIndex);
        }
      }
    }
    // Native transcripts can rewrite text or prepend attachment markers. Only
    // snapshot-replayed entries are owned by this snapshot, never live sends.
    if (session.pendingInputs !== undefined) {
      const queuedIds = new Set(session.pendingInputs.map((p) => p.pendingId));
      const replayedBeforeFetch = new Set(
        stateBeforeFetch.pendingUserMessages.filter((p) => p.replayed).map((p) => p.tempId),
      );
      pending = pending.filter(
        (p) => !replayedBeforeFetch.has(p.tempId) || queuedIds.has(p.tempId),
      );
    }
    if (pending !== shellSettlement.pendingUserMessages) patch.pendingUserMessages = pending;
    let nextBlocks = reconciledBlocks;
    if (unseen.length > 0) {
      // Splice the gap's committed items ahead of the active turn's
      // replayed in-flight region (its itemId-less blocks, rebuilt by the
      // pump at the tail). With no replay region yet, anchor AFTER the
      // rid's last block: the rid's gap items are newer than its pre-gap
      // committed blocks, so before-its-first would invert the bubble.
      // No rid blocks at all: append; the later replay lands after.
      const rid = s.activeResponse?.state === "streaming" ? s.activeResponse.responseId : null;
      // A card answered before the gap whose call the gap persisted comes
      // back rebuilt in `unseen` — drop the live copy before anchoring.
      const kept = withoutRebuiltUserInputCards(reconciledBlocks, unseen);
      let at = -1;
      if (rid) {
        at = kept.findIndex((b) => b.ctx.responseId === rid && !b.ctx.itemId);
        if (at === -1) {
          const lastRid = kept.findLastIndex((b) => b.ctx.responseId === rid);
          if (lastRid !== -1) at = lastRid + 1;
        }
      }
      nextBlocks =
        at >= 0 ? [...kept.slice(0, at), ...unseen, ...kept.slice(at)] : [...kept, ...unseen];
    }
    nextBlocks = withoutDeliveredSendFailureCards(
      nextBlocks,
      snapshotItemIds,
      committedUserTextsOf(unseen),
      session,
    );
    // Recover elicitation state the dead socket swallowed: gap-fired
    // prompts, gap-resolved cards, and re-parked prompts whose card
    // was auto-cleared. Items can't resupply these (elicitations are
    // never items), so this is the only path that fixes them short of
    // a full page refresh.
    const reconciled = reconcileElicitationBlocks(
      nextBlocks,
      snapshotPending,
      preGapElicitations.pending,
      preGapElicitations.revivable,
      preGapElicitations.cards,
      id,
    );
    if (reconciled !== null) nextBlocks = reconciled;
    nextBlocks =
      snapshotCompactionSpinners(nextBlocks, s.activeResponse, patch.activeResponse) ?? nextBlocks;
    if (nextBlocks !== s.blocks) patch.blocks = nextBlocks;
    return patch;
  });
  if (session.usageIncluded === false) void hydrateSessionUsage(id);
  queueAnsweredElicitationRechecks(id, snapshotPending, get().blocks);
  return "applied";
}

/**
 * Re-read the session state no stream event signals, after a planned handoff
 * proved the stream missed nothing.
 *
 * A gap catch-up (`reconcileOnReconnect`) re-reads items and settles the turn;
 * neither is owed when every event arrived. Some state still changes without an
 * event (a title, labels, model or effort set through `PATCH`, failed and pending
 * inputs, background agents, cost rolled up from another server process), and
 * the reconnect reads were its refresh, so those two reads stay: the session
 * snapshot, into the shared `["session", id]` cache and the status fields, and
 * its usage. The turn lifecycle is left to the live events.
 */
async function refreshUnsignalledState(id: string, set: Setter, get: Getter): Promise<void> {
  if (queryClient === null) return;
  const client = queryClient;
  const stateBeforeFetch = get();
  const launchBeforeFetch = mcpStartupBeforeSnapshot(id, stateBeforeFetch);
  const generation = stateBeforeFetch.historyGeneration;
  let session: Session;
  try {
    session = await withReadTimeout((signal) => getSessionSlim(id, { signal }));
  } catch {
    return;
  }
  if (isConversationDisposed(id) || get().historyGeneration !== generation) return;
  client.setQueryData(["session", id], session);
  set((s) => reconnectStatusPatch(session, s, launchBeforeFetch, stateBeforeFetch, false));
  if (session.usageIncluded === false) void hydrateSessionUsage(id);
}

// ── Presence idle reporting ─────────────────────────────────────────
// The stream GET's `idle` query param is the entire client→server
// presence uplink (no dedicated endpoint), so an idle flip is delivered
// by recycling the live stream attempt — the same abort-and-reopen the
// ingress already forces every ~5 minutes. The tracker aborts only the
// per-attempt controller; the outer controller (teardown) stays live.
// One entry per live stream: an idle flip must recycle EVERY open stream,
// since each carries its own `idle` uplink. A single entry would leave
// all but one stream reporting a stale flag once streams outlive a switch.
// Each entry is that stream's planned recycle (see `startStreamPump`).
const presenceRecycles = new Set<() => void>();
const presenceIdle = createPresenceIdleTracker({
  onFlip: () => {
    // Copy first: a recycle can settle its attempt's `finally`, which mutates
    // this set while we iterate it.
    for (const recycle of [...presenceRecycles]) recycle();
  },
});

// ── Planned stream handoff ──────────────────────────────────────────
// A planned recycle (the age cap below, or a presence flip) opens the
// replacement stream before closing the old one, and moves the pump onto it
// once the server's stream positions prove nothing fell between them (see
// `streamHandoff`). A replacement the old stream never caught up with becomes the
// reconnect's stream, with the full catch-up; one that never answers, or whose
// position can't be compared, is reopened.

/** How long a replacement stream gets to send its first frame. */
export const HANDOFF_READY_TIMEOUT_MS = 10_000;
/** How long the old stream gets to deliver through the replacement's joining position. */
export const HANDOFF_CATCHUP_TIMEOUT_MS = 5_000;
/** How long a handoff waits for its turn before it reopens instead, staying under the ingress cap. */
export const HANDOFF_QUEUE_DEADLINE_MS = 10_000;

// Handoffs run one at a time page-wide, each holding one extra origin-wide
// stream slot for its overlap: an HTTP/1.1 page keeps only a few connections
// free beside its live streams.
let handoffQueue: Promise<unknown> = Promise.resolve();

function inHandoffQueue(run: () => Promise<void>): Promise<void> {
  const turn = handoffQueue.then(run, run);
  handoffQueue = turn.catch(() => undefined);
  return turn;
}

/** An open replacement stream a handoff passes to the reconnect loop. */
interface CarriedStream {
  response: Response;
  attempt: AbortController;
  idle: boolean;
  host: string | null;
}

/** Holds the handoff queue until `done` settles. Tests only. */
export function occupyHandoffQueueForTest(done: Promise<void>): void {
  void inHandoffQueue(() => done);
}

/**
 * The position a stream joined at, from its first frame (the ready heartbeat).
 *
 * @returns The position, or `null` when the first frame carries none, or the
 *   stream ends or `signal` aborts first.
 */
async function readJoinedPosition(
  frames: SseFrameReader,
  signal: AbortSignal,
): Promise<{ position: StreamPosition | null } | null> {
  let onAbort: () => void = () => {};
  const aborted = new Promise<null>((resolve) => {
    onAbort = () => resolve(null);
    signal.addEventListener("abort", onAbort, { once: true });
  });
  try {
    const frame = signal.aborted
      ? null
      : await Promise.race([frames.next().catch(() => null), aborted]);
    return frame === null || signal.aborted ? null : { position: parseStreamPosition(frame.id) };
  } finally {
    signal.removeEventListener("abort", onAbort);
  }
}

// ── Stream liveness ─────────────────────────────────────────────────
// When bytes last arrived on each live stream attempt (heartbeats
// included), stamped from the moment the attempt starts. Lets the fast
// paths below tell a stream that is merely quiet from one that is
// probably dead — tracked per attempt, since background conversations
// hold streams of their own.
const streamAttemptActivity = new Map<AbortController, number>();

// Two missed 15 s server heartbeats plus slack. Deliberately shorter than
// the stall guard's own window (`SSE_STALL_TIMEOUT_MS`): the guard is the
// ceiling; these event-driven checks make the common cases immediate.
export const SSE_STALE_RECYCLE_MS = 35_000;

// Reopen each stream before the Databricks ingress's ~5-minute cap, which can
// drop it without a close the client sees; the stall guard would then take
// up to `SSE_STALL_TIMEOUT_MS` to notice, leaving the transcript stale. This
// planned recycle hands off to a replacement stream (see `startStreamPump`).
export const SSE_MAX_STREAM_AGE_MS = 270_000;

/**
 * Recycle every live stream attempt that looks dead — no bytes for
 * `SSE_STALE_RECYCLE_MS` while its connection is supposedly up.
 *
 * Fired on the two moments a half-open socket is most likely to be
 * discovered: the tab becoming visible again (wake from sleep) and the
 * browser regaining network. Aborting only the per-attempt controller
 * funnels each pump into its normal reconnect + snapshot reconcile
 * (background pumps add their own jitter); a healthy stream (fresh
 * bytes) is left untouched, so alt-tabbing never churns connections.
 */
function recycleStreamIfStale(): void {
  const now = Date.now();
  // Copy first: aborting settles each attempt's `finally`, which deletes
  // from this map while we iterate it.
  for (const [attempt, lastActivityAt] of [...streamAttemptActivity]) {
    if (now - lastActivityAt > SSE_STALE_RECYCLE_MS) attempt.abort();
  }
}

if (typeof document !== "undefined") {
  document.addEventListener("visibilitychange", () => {
    presenceIdle.handleVisibilityChange(document.hidden);
    if (!document.hidden) recycleStreamIfStale();
  });
}
if (typeof window !== "undefined") {
  window.addEventListener("online", () => recycleStreamIfStale());
}

/**
 * Own the session SSE stream for the lifetime of a bound conversation,
 * reconnecting transparently across drops.
 *
 * One connection at a time: open `/stream`, pump it via
 * `pumpStreamEvents`, and on a `"dropped"` end (the Databricks Apps ingress
 * recycling the long-lived HTTP/2 stream at its ~5-min cap, or any
 * connection break) re-subscribe after a jittered backoff. Stops only on
 * intentional teardown (`"aborted"` — switchTo / unmount), a conversation
 * switch (`"switched"`), a deliberate server close (`"server_closed"` —
 * the `[DONE]` sentinel), or a permanent open failure (401/403/404).
 *
 * `abortController` is held across reconnect attempts (so `send`'s
 * `ensureBoundSession` doesn't see a dead binding and rebind redundantly
 * during a transient gap) and cleared only when this loop exits.
 *
 * On a re-connect — but not the first connect, whose snapshot `bindStream`
 * already hydrates — the loop drops the stale in-flight bubble and
 * reconciles the committed snapshot concurrently with the live pump, so
 * the server's replay rebuilds the streaming turn without duplication and
 * a gap-completed turn isn't lost.
 *
 * A planned recycle (the `SSE_MAX_STREAM_AGE_MS` age cap, or a presence idle
 * flip) opens the replacement before closing the current stream, and moves
 * the pump onto it only when the server's stream positions prove nothing fell
 * between them (`SpliceableSseBody`). That handoff owes no items backfill or
 * status follow-ups; it re-reads only what no event signals
 * (`refreshUnsignalledState`). A replacement refused by a rate limit leaves the
 * current stream open and retries after the window. Anything else unproven,
 * including no free stream slot for the overlap, aborts the current stream
 * for the reconnect above.
 */
export async function startStreamPump(
  id: string,
  controller: AbortController,
  set: Setter,
  get: Getter,
  ignoredNativeMessageIds: Set<string> = new Set<string>(),
): Promise<void> {
  nativePreviewTombstonesByController.set(controller, ignoredNativeMessageIds);
  let failedOpens = 0;
  let statusReconcileInFlight = false;
  // Ordinary failed opens still use bindStream's initial snapshot; successful
  // connections and host readdresses need reconnect reconciliation.
  let hasConnected = false;
  // The open currently live, so routing changes and missed events can recycle it.
  let liveAttempt: AbortController | null = null;
  let backfillRuns = 0;
  const missedEventRecovery: MissedEventRecovery = {
    recycleStream: () => {
      if (liveAttempt === null || !hasConnected) return false;
      liveAttempt.abort();
      return true;
    },
    revealedPendingIds: new Set<string>(),
    recycledTurnKeys: new Set<string>(),
    backfillOwed: false,
    backfill: async (settleStatus) => {
      backfillRuns += 1;
      const run = backfillRuns;
      const outcome = await reconcileOnReconnect(
        id,
        set,
        get,
        ignoredNativeMessageIds,
        settleStatus,
      );
      // A slower earlier run must not overwrite the latest run's outcome.
      if (run === backfillRuns) missedEventRecovery.backfillOwed = outcome === "failed";
    },
  };
  // Shared by the periodic reconcile and the post-reconnect catch-up burst so
  // reconciliations stay serialized: a catch-up tick that straddles a slow
  // snapshot fetch (or the periodic tick) is skipped rather than issuing a
  // duplicate concurrent backfill.
  const runGuardedStatusReconcile = (): void => {
    if (
      statusReconcileInFlight ||
      (reducedUiPollingEnabled() && document.visibilityState === "hidden")
    )
      return;
    statusReconcileInFlight = true;
    void reconcileActiveSessionStatus(id, controller, set, get, missedEventRecovery).finally(() => {
      statusReconcileInFlight = false;
    });
  };
  const stopStatusReconcile = startVisibleInterval(
    runGuardedStatusReconcile,
    ACTIVE_SESSION_STATUS_RECONCILE_INTERVAL_MS,
  );
  // Pending post-reconnect catch-up timers. Tracked so each reconnect cancels
  // the previous burst before scheduling a new one — otherwise recurring
  // reconnects (the ~5-min ingress recycle) would accumulate timers on the
  // long-lived controller. Cleared on teardown in the outer `finally`.
  let catchupTimers: number[] = [];
  const clearCatchupTimers = (): void => {
    for (const timer of catchupTimers) window.clearTimeout(timer);
    catchupTimers = [];
  };
  // Re-read at each catch-up delay, replacing any prior burst: the full status if asked
  // (on screen only) and, while a launch shows, its stage on screen or not.
  const scheduleStatusCatchup = (withStatus: boolean): void => {
    if (typeof window === "undefined") return;
    clearCatchupTimers();
    catchupTimers = RECONNECT_STATUS_CATCHUP_DELAYS_MS.map((delayMs) =>
      window.setTimeout(() => {
        if (controller.signal.aborted || isConversationDisposed(id)) return;
        if (withStatus) runGuardedStatusReconcile();
        const launch = get().sandboxStatus;
        if (launch !== null && launch.stage !== "failed") void reconcileLaunchStatus(id, set, get);
      }, delayMs),
    );
  };
  // Consecutive 404s only — reset on any non-404 outcome (success or a
  // different-status failure), so a 404 has to persist across attempts to
  // count toward the cap below.
  let consecutive404s = 0;
  // When login-page answers began, since the last successful stream open.
  let nonSseAnswersSince: number | null = null;
  let previousStreamEpoch: string | null = null;
  const nativePreviewBaselines = new Map<string, string>();
  // A host can be learned while an open is pending or backing off; the bind
  // snapshot may predate that gap even without a successful open.
  let hostReaddressed = false;
  // The host the latest open was addressed to.
  let openedHost = getSessionHost(id);
  const unsubscribeHost = isDatabricksWorkspace()
    ? subscribeSessionHostChanges(() => {
        const host = getSessionHost(id);
        if (host !== null && host !== openedHost) {
          hostReaddressed = true;
          liveAttempt?.abort();
        }
      })
    : undefined;
  // An open replacement the old stream never caught up with. It becomes the next
  // connection in place of a new open, so the server sets up one stream, not two.
  let carried: CarriedStream | null = null;
  const takeCarried = (): CarriedStream | null => {
    const next = carried;
    carried = null;
    return next;
  };
  // A reconnect loop is inherently sequential — open → pump → reconnect —
  // so its awaits cannot be parallelized; no-await-in-loop doesn't apply.
  /* eslint-disable no-await-in-loop */
  try {
    while (!controller.signal.aborted && !isConversationDisposed(id)) {
      // Once the stream drops, a stop still waiting can't tell if its turn ended meanwhile.
      if (hasConnected) dropUnconfirmedStop(id, set, controller);
      let reuse = takeCarried();
      // Presence or the session's host changed while the handoff ran: open a stream that
      // reports the current flag, to the current host. A host move leaves
      // `hostReaddressed` set, so the reopen runs the full catch-up.
      if (
        reuse !== null &&
        (reuse.idle !== presenceIdle.idleNow() || reuse.host !== getSessionHost(id))
      ) {
        reuse.attempt.abort();
        void reuse.response.body?.cancel().catch(() => {});
        reuse = null;
      }
      // Back off only between consecutive failed opens. A drop after a
      // healthy connection (the benign ~5-min ingress recycle) leaves
      // failedOpens at 0, so it reconnects instantly with no delay, unless
      // the page is being rate limited: then it waits that out first, once.
      if (reuse === null && failedOpens > 0) {
        await awaitReconnectDelay(failedOpens, controller.signal);
        if (controller.signal.aborted || isConversationDisposed(id)) break;
      } else if (reuse === null && hasConnected) {
        // Stagger a BACKGROUND conversation's reconnect. The ingress caps every
        // stream at ~5 minutes, and streams opened together recycle together, so
        // without this a tab holding N conversations fires N reconnects — each
        // with a snapshot + items fetch — in one burst. The conversation on
        // screen is never delayed by this.
        const waitMs = Math.max(
          rateLimitWaitMs(),
          conversationRegistry.getActive()?.id !== id ? backgroundReconnectJitter() : 0,
        );
        if (waitMs > 0) {
          await abortableDelay(waitMs, controller.signal);
          if (controller.signal.aborted || isConversationDisposed(id)) break;
        }
      }

      // Presence and host-routing changes recycle only this connection.
      // Outer aborts still cancel the live fetch and the whole binding.
      // A planned handoff replaces it with its successor's controller.
      let attempt = reuse?.attempt ?? new AbortController();
      const onOuterAbort = () => attempt.abort();
      controller.signal.addEventListener("abort", onOuterAbort);
      // Stamped from attempt start so the wake fast-path can also recycle
      // an open that has hung past the stale window, not just a dead body.
      streamAttemptActivity.set(attempt, Date.now());
      openedHost = reuse?.host ?? getSessionHost(id);
      liveAttempt = attempt;
      let maxAgeTimer: ReturnType<typeof setTimeout> | null = null;
      // Whether this attempt opened, so its close is signaled exactly once.
      let streamOpened = false;
      // The bytes the pump parses, once the stream is open.
      let splice: SpliceableSseBody | null = null;
      let handoff: Promise<void> | null = null;
      // A recycle deferred by a rate-limited replacement.
      let recycleRetry: ReturnType<typeof setTimeout> | null = null;

      // Open the replacement and move the pump onto it when the server's positions
      // prove nothing fell between the two connections; otherwise the loop reconnects
      // (on the replacement, if the old stream never caught up with it) and catches up.
      // Resolves whether the replacement took over reporting a presence flag that has
      // since changed.
      const handOff = async (): Promise<boolean> => {
        const old = attempt;
        const live = splice;
        if (live === null) return false;
        // Stagger background streams as their reconnects are, and wait out an
        // open rate-limit window before asking for another stream.
        const waitMs = Math.max(
          rateLimitWaitMs(),
          conversationRegistry.getActive()?.id !== id ? backgroundReconnectJitter() : 0,
        );
        if (waitMs > 0) await abortableDelay(waitMs, old.signal);
        let rateLimited = false;
        let stalePresence = false;
        const fallBack = (): void => {
          if (!old.signal.aborted) old.abort();
        };
        // Streams that reach the age cap together queue up; one still waiting at the
        // deadline reopens rather than outlive the ingress cap.
        const queueDeadline = setTimeout(fallBack, HANDOFF_QUEUE_DEADLINE_MS);
        await inHandoffQueue(async () => {
          clearTimeout(queueDeadline);
          if (old.signal.aborted) return;
          // A window opened while this handoff waited its turn: keep the old stream.
          if (rateLimitWaitMs() > 0) {
            rateLimited = true;
            return;
          }
          // The overlap holds an extra origin-wide slot. Never evict one for it.
          const slot = await getStreamSlotManager().tryAcquire();
          if (slot === null) return fallBack();
          const next = new AbortController();
          // Tied to the old attempt, and through it to the binding, until adopted.
          const abortNext = (): void => next.abort();
          old.signal.addEventListener("abort", abortNext, { once: true });
          const readyDeadline = setTimeout(abortNext, HANDOFF_READY_TIMEOUT_MS);
          let frames: SseFrameReader | null = null;
          // The replacement's bytes, untouched, for the reconnect if continuity is unproven.
          let untouched: ReadableStream<Uint8Array> | null = null;
          let adopted = false;
          let carriedOn = false;
          try {
            if (old.signal.aborted) return;
            const idle = presenceIdle.idleNow();
            const host = getSessionHost(id);
            let res: Response;
            try {
              res = await openSessionStream(id, next.signal, { idle });
            } catch {
              return fallBack();
            }
            if (old.signal.aborted) {
              void res.body?.cancel().catch(() => {});
              return;
            }
            if (res.status === 429) {
              // Keep the old stream. The 429 opened the page's rate-limit window,
              // which the retry waits out.
              void res.body?.cancel().catch(() => {});
              rateLimited = true;
              return;
            }
            const contentType = res.headers.get("content-type") ?? "";
            if (!res.ok || !res.body || !contentType.toLowerCase().includes("text/event-stream")) {
              void res.body?.cancel().catch(() => {});
              return fallBack();
            }
            const [probe, rest] = res.body.tee();
            untouched = rest;
            frames = new SseFrameReader(
              withStallGuard(probe, {
                onActivity: () => {
                  if (attempt === next) streamAttemptActivity.set(next, Date.now());
                },
                onStall: () =>
                  console.warn(
                    `Session ${id}: no stream bytes in ${SSE_STALL_TIMEOUT_MS} ms; reconnecting`,
                  ),
              }),
            );
            const first = await readJoinedPosition(frames, next.signal);
            clearTimeout(readyDeadline);
            // No first frame: the replacement is dead, so reopen.
            if (first === null) return fallBack();
            const joined = first.position;
            // Switch where the old stream stands once it has delivered the replacement's
            // joining position in full (see `streamHandoff`).
            const outcome =
              joined === null
                ? "unusable"
                : await live.switchAt(joined, frames, HANDOFF_CATCHUP_TIMEOUT_MS, next.signal);
            if (old.signal.aborted) return;
            // No position, or another topic's: both connections may carry events the pump
            // can't tell apart, so reopen.
            if (outcome === "unusable") return fallBack();
            if (outcome === "behind") {
              // The old stream never got there, so the replacement holds nothing it delivered:
              // it becomes the reconnect's stream, read from its first byte, so the full
              // catch-up runs on it and nothing reopens.
              carried = {
                response: new Response(untouched, {
                  status: res.status,
                  statusText: res.statusText,
                  headers: res.headers,
                }),
                attempt: next,
                idle,
                host,
              };
              carriedOn = true;
              old.signal.removeEventListener("abort", abortNext);
              frames.cancel();
              old.abort();
              return;
            }
            // Switched: the old stream delivered everything before the replacement joined.
            void untouched.cancel().catch(() => {});
            untouched = null;
            old.signal.removeEventListener("abort", abortNext);
            adopted = true;
            attempt = next;
            liveAttempt = next;
            streamAttemptActivity.delete(old);
            streamAttemptActivity.set(next, Date.now());
            openedHost = host;
            previousStreamEpoch = res.headers.get("x-omnigent-stream-epoch");
            if (maxAgeTimer !== null) clearTimeout(maxAgeTimer);
            maxAgeTimer = setTimeout(recycle, SSE_MAX_STREAM_AGE_MS);
            presenceIdle.noteReported(idle);
            // The stream stays open throughout; an open Tasks tab still re-syncs its journal.
            noteSessionStreamOpen(id, true);
            noteSessionStreamClosed(id);
            old.abort();
            // Nothing was missed, so no items or turn catch-up; re-read only what
            // no stream event signals.
            void refreshUnsignalledState(id, set, get).catch((err: unknown) =>
              console.warn(`Session ${id}: refresh after a stream handoff failed`, err),
            );
            // Past the joining position the replacement's snapshot was dropped. Its prompt to
            // refetch the changed files is the one part a live stream may not repeat.
            if (outcome === "past") scheduleWorkspaceFilesystemInvalidation(id);
            stalePresence = presenceIdle.idleNow() !== idle;
          } finally {
            clearTimeout(readyDeadline);
            old.signal.removeEventListener("abort", abortNext);
            if (!carriedOn) {
              void untouched?.cancel().catch(() => {});
              if (!adopted) {
                frames?.cancel();
                next.abort();
              }
            }
            void slot.release();
          }
        });
        if (rateLimited && !old.signal.aborted) {
          // Floored, so a refusal that opened no window can't spin.
          recycleRetry = setTimeout(recycle, Math.max(rateLimitWaitMs(), RATE_LIMIT_BASE_MS));
        }
        return stalePresence;
      };

      // A planned recycle: the age cap, or a presence flip.
      const recycle = (): void => {
        if (recycleRetry !== null) {
          clearTimeout(recycleRetry);
          recycleRetry = null;
        }
        // An ended stream is the reconnect loop's; one handoff at a time.
        if (attempt.signal.aborted || handoff !== null) return;
        // Not open yet, or a server without stream positions: abort and reopen.
        if (splice?.position == null) {
          attempt.abort();
          return;
        }
        const old = attempt;
        handoff = handOff()
          .catch(() => {
            // An unexpected failure before the replacement took over: reopen instead.
            if (attempt === old && !old.signal.aborted) old.abort();
            return false;
          })
          .then((stalePresence) => {
            handoff = null;
            if (stalePresence) recycle();
          });
      };
      presenceRecycles.add(recycle);
      try {
        const idle = reuse?.idle ?? presenceIdle.idleNow();
        let streamRes: Response;
        try {
          streamRes = reuse?.response ?? (await openSessionStream(id, attempt.signal, { idle }));
        } catch (err) {
          if (err instanceof Error && err.name === "AbortError") {
            if (controller.signal.aborted || isConversationDisposed(id)) break;
            // Only the attempt was aborted; reopen with current presence
            // and host routing without discarding the stream binding.
            continue;
          }
          if (isConversationDisposed(id)) break;
          console.warn(`Session ${id}: stream connect failed, will retry`, err);
          failedOpens += 1;
          // Offline failures are the network, not the sign-in, so only probe while online.
          if (navigator.onLine && (await streamSignInExpired(id, failedOpens, controller.signal))) {
            failUnavailableStream(set, null, SIGN_IN_NOTICE);
            set({ status: "idle" });
            break;
          }
          continue;
        }

        if (controller.signal.aborted || isConversationDisposed(id)) break;
        if (!streamRes.ok || !streamRes.body) {
          // Release the unconsumed error-response body so the underlying fetch
          // connection is freed promptly rather than lingering across retries.
          void streamRes.body?.cancel().catch(() => {});
          // 401/403 won't fix themselves by retrying — give up and settle the
          // local send lifecycle so the user isn't left on a silent spinner.
          // `sessionStatus` is NOT touched: losing our stream says nothing
          // about what the agent is doing (it may well still be mid-turn), and
          // only the server may declare a session failed. The dropped stream
          // surfaces as offline liveness via ConnectionIndicator.
          if (streamRes.status === 401 || streamRes.status === 403) {
            console.warn(`Session ${id}: stream unavailable (${streamRes.status}), giving up`);
            failUnavailableStream(set, `stream unavailable (${streamRes.status})`);
            set({ status: "idle" });
            break;
          }
          // A reverse proxy routinely serves 404 for the stream route while
          // the backend container restarts, so treat it like a transient
          // failure up to a cap — only a 404 that outlives that window (a
          // truly deleted/invalid conversation) gives up.
          if (streamRes.status === 404) {
            consecutive404s += 1;
            if (consecutive404s > MAX_TRANSIENT_404_RETRIES) {
              console.warn(
                `Session ${id}: stream unavailable (404) after ${consecutive404s} attempts, giving up`,
              );
              // Local lifecycle only — see the 401/403 branch above for why
              // `sessionStatus` is left to the server.
              finalizeActive(set, "failed", "stream unavailable (404)", null);
              set({ status: "idle" });
              break;
            }
            console.warn(
              `Session ${id}: stream open failed (404, attempt ${consecutive404s}/${MAX_TRANSIENT_404_RETRIES}), will retry`,
            );
            failedOpens += 1;
            continue;
          }
          console.warn(`Session ${id}: stream open failed (${streamRes.status}), will retry`);
          failedOpens += 1;
          continue;
        }
        // A login page from an auth layer would pump as a clean drop and reconnect
        // in a hot loop; back off on it instead, and give up like a 401 once it persists.
        const contentType = streamRes.headers.get("content-type") ?? "";
        if (!contentType.toLowerCase().includes("text/event-stream")) {
          void streamRes.body.cancel().catch(() => {});
          nonSseAnswersSince ??= Date.now();
          if (Date.now() - nonSseAnswersSince >= NON_SSE_STREAM_GIVE_UP_MS) {
            console.warn(
              `Session ${id}: stream open returned '${contentType}' for ${NON_SSE_STREAM_GIVE_UP_MS} ms, giving up`,
            );
            failUnavailableStream(set, null);
            set({ status: "idle" });
            break;
          }
          console.warn(`Session ${id}: stream open returned '${contentType}', will retry`);
          failedOpens += 1;
          if (await streamSignInExpired(id, failedOpens, controller.signal)) {
            failUnavailableStream(set, null, SIGN_IN_NOTICE);
            set({ status: "idle" });
            break;
          }
          continue;
        }

        const reconnecting = hasConnected || hostReaddressed;
        const streamEpoch = streamRes.headers.get("x-omnigent-stream-epoch");
        if (!hasConnected) clearSseLog(id);
        hasConnected = true;
        streamOpened = true;
        noteSessionStreamOpen(id, reconnecting);
        hostReaddressed = false;
        failedOpens = 0;
        consecutive404s = 0;
        nonSseAnswersSince = null;
        presenceIdle.noteReported(idle);
        streamAttemptActivity.set(attempt, Date.now());
        maxAgeTimer = setTimeout(recycle, SSE_MAX_STREAM_AGE_MS);
        if (reconnecting) {
          if (previousStreamEpoch === null || streamEpoch === null) {
            nativePreviewBaselines.clear();
          } else if (previousStreamEpoch !== streamEpoch) {
            nativePreviewBaselines.clear();
            for (const block of get().blocks) {
              if (isLiveProvisionalBlock(block) && block.type === "text_done" && block.ctx.itemId) {
                nativePreviewBaselines.set(block.ctx.itemId, block.fullText);
              }
            }
          }
          const liveIds = new Set(
            get()
              .blocks.filter(isLiveProvisionalBlock)
              .map((block) => block.ctx.itemId),
          );
          for (const itemId of nativePreviewBaselines.keys()) {
            if (!liveIds.has(itemId)) nativePreviewBaselines.delete(itemId);
          }
          dropEphemeralInFlightBlocks(
            id,
            set,
            nativePreviewBaselines.size > 0 ? nativePreviewBaselines : null,
          );
        }
        previousStreamEpoch = streamEpoch;
        // Guard the byte stream with a silence watchdog: the server
        // heartbeats every 15 s, so a longer gap means a half-open socket
        // (laptop sleep, network path change, proxy reap). The guard ends
        // the stream like a transport drop, and this loop's reconnect +
        // reconcile resupplies whatever committed during the dead window —
        // without it the pump blocks in read() forever and the transcript
        // silently freezes until a page reload.
        const opened = attempt;
        const guardedBody = withStallGuard(streamRes.body, {
          onActivity: () => {
            if (attempt === opened) streamAttemptActivity.set(opened, Date.now());
          },
          onStall: () =>
            console.warn(
              `Session ${id}: no stream bytes in ${SSE_STALL_TIMEOUT_MS} ms; reconnecting`,
            ),
        });
        // Whole frames, so a planned handoff can splice in a replacement connection.
        splice = new SpliceableSseBody(new SseFrameReader(guardedBody));
        // Start the pump, then reconcile the snapshot concurrently (race-safe
        // via itemId dedup) — mirrors bindStream's stream-then-snapshot order.
        const pumpPromise = pumpStreamEvents(
          id,
          splice.body,
          controller,
          set,
          get,
          undefined,
          ignoredNativeMessageIds,
        );
        if (reconnecting) {
          await missedEventRecovery.backfill(true);
          // reconcileOnReconnect can read a stale "running" when the server
          // just restarted and hasn't reprocessed the turn's completion yet,
          // stranding the tab on "Working…" until the 60s periodic reconcile.
          // Re-read status a few times over the next ~20s so a status that
          // settles shortly after reconnect clears in seconds. Guarded +
          // idempotent, and scoped to the active conversation by
          // reconcileActiveSessionStatus itself.
          scheduleStatusCatchup(true);
        } else {
          // A launch's `ready` sent before this first open subscribed is in no snapshot
          // read yet, so re-read its stage over the next ~20 s while it still shows.
          scheduleStatusCatchup(false);
        }
        let reason = await pumpPromise;

        // Presence or host changes abort only the attempt; a live outer
        // controller means the pump must reconnect and reconcile the gap.
        if (reason === "aborted" && !controller.signal.aborted) {
          reason = "dropped";
        }
        // Only a transport drop is reconnectable; everything else ends the loop.
        if (reason !== "dropped") break;
        if (!controller.signal.aborted && !isConversationDisposed(id)) {
          markLivePreviewsInterrupted(id, set);
        }
      } finally {
        if (streamOpened) noteSessionStreamClosed(id);
        if (maxAgeTimer !== null) clearTimeout(maxAgeTimer);
        if (recycleRetry !== null) clearTimeout(recycleRetry);
        liveAttempt = null;
        controller.signal.removeEventListener("abort", onOuterAbort);
        presenceRecycles.delete(recycle);
        streamAttemptActivity.delete(attempt);
        // Ends a handoff still in flight: its replacement is tied to this attempt.
        attempt.abort();
      }
    }
  } finally {
    // A replacement carried past the loop's end (teardown) closes with it.
    const leftover = takeCarried();
    if (leftover !== null) {
      leftover.attempt.abort();
      void leftover.response.body?.cancel().catch(() => {});
    }
    unsubscribeHost?.();
    stopStatusReconcile();
    clearCatchupTimers();
    // This stream is gone for good, so it can't confirm a stop pressed on it.
    dropUnconfirmedStop(id, set, controller);
    if (get().abortController === controller) {
      set({ abortController: null });
    }
  }
  /* eslint-enable no-await-in-loop */
}

// Spread background reconnects over a few seconds so N conversations recycling
// at the same ingress deadline don't fire N snapshot fetches at once. Small
// enough that a backgrounded conversation is still current well before the user
// could switch to it.
const BACKGROUND_RECONNECT_JITTER_MAX_MS = 3_000;

function backgroundReconnectJitter(): number {
  return Math.random() * BACKGROUND_RECONNECT_JITTER_MAX_MS;
}

/**
 * Coalesces a frame's worth of work onto a single callback.
 *
 * `schedule` is single-flight — calling it again while a frame is
 * already pending is a no-op, so N appends within one frame collapse
 * to one flush. `cancel` drops the pending frame without firing it.
 */
export interface FrameScheduler {
  schedule: (cb: () => void) => void;
  cancel: () => void;
}

/**
 * Default `FrameScheduler` backed by `requestAnimationFrame`, so block
 * appends paint at most once per browser frame. Falls back to a 0 ms
 * timer where rAF is absent (SSR / non-DOM); each pump owns its own
 * instance so cancelling one stream's frame can't drop another's.
 */
function createRafScheduler(): FrameScheduler {
  const raf: (cb: () => void) => number =
    typeof requestAnimationFrame === "function"
      ? (cb) => requestAnimationFrame(() => cb())
      : (cb) => setTimeout(cb, 0) as unknown as number;
  const caf: (handle: number) => void =
    typeof cancelAnimationFrame === "function"
      ? (handle) => cancelAnimationFrame(handle)
      : (handle) => clearTimeout(handle);
  let handle: number | null = null;
  return {
    schedule(cb) {
      if (handle !== null) return;
      handle = raf(() => {
        handle = null;
        cb();
      });
    },
    cancel() {
      if (handle !== null) {
        caf(handle);
        handle = null;
      }
    },
  };
}

/**
 * Why a single `pumpStreamEvents` connection ended — see that function's
 * `:returns:`. Only `"dropped"` is reconnectable.
 */
export type StreamEndReason = "aborted" | "switched" | "server_closed" | "dropped";

/**
 * Drive the session SSE stream → BlockStream reducer → state.blocks.
 *
 * Runs for the lifetime of the bound session. Exits on AbortError
 * (when switchTo aborts the controller to bind a different session).
 * Stream-delivered blocks plain-append; the renderer derives ordering
 * from their position in `blocks` plus any trailing entries in
 * `pendingUserMessages`.
 *
 * Batching: reducer-emitted blocks are buffered and flushed in a single
 * `set` per animation frame (`scheduler`), so a fast token stream that
 * emits dozens of `text_chunk` blocks per frame triggers one React
 * commit instead of dozens. The first content block of each response
 * flushes synchronously so first-token paint isn't delayed by a frame,
 * and the buffer is force-flushed before `response_end` side effects so
 * the terminal bubble state is never a frame behind. A pending frame is
 * cancelled (and its buffer dropped) when the pump unwinds — switchTo /
 * abort — so a queued flush can't apply this stream's blocks onto a
 * different session.
 *
 * Dedupe: per-block itemId guard against snapshot collisions, checked
 * against both committed `blocks` and the not-yet-flushed buffer via
 * `seenItemIds`. Empty `itemId` means "no canonical id yet" (e.g.
 * text/reasoning chunks) and bypasses the dedupe.
 *
 * :param scheduler: frame batcher. Defaults to a rAF-backed scheduler;
 *     tests inject a manual one to fire flushes deterministically.
 * :returns: Why the connection ended, so the reconnect loop in
 *     `startStreamPump` can decide whether to re-subscribe:
 *     ``"aborted"`` (switchTo / unmount), ``"switched"`` (conversation
 *     changed mid-pump), ``"server_closed"`` (the server's ``[DONE]``
 *     sentinel — a deliberate close, don't reconnect), or ``"dropped"``
 *     (the byte stream ended or threw without ``[DONE]`` — a transport
 *     drop such as the Databricks Apps ~5-min stream cap, reconnect).
 *     This function deliberately does NOT mark the session failed or
 *     clear `abortController`; the loop owns lifecycle so a transient
 *     drop doesn't flash a failure or trigger a redundant rebind.
 */

/** Whether a block is a provisional live-streaming text preview. */
function isLiveProvisionalBlock(b: AnyBlock): boolean {
  return b.ctx.itemId?.startsWith(LIVE_ITEM_PREFIX) ?? false;
}

/** Suppress future chunks for a provisional preview that is no longer valid. */
function ignoreLivePreview(block: AnyBlock | undefined, ignoredMessageIds: Set<string>): void {
  const itemId = block?.ctx.itemId;
  if (!itemId?.startsWith(LIVE_ITEM_PREFIX)) return;
  ignoredMessageIds.add(itemId.slice(LIVE_ITEM_PREFIX.length));
}

/** Return persisted native preview ids finalized by assistant messages. */
function nativeCompletedMessageIds(items: ConversationItem[]): Set<string> {
  return new Set(
    items
      .filter(
        (item): item is MessageItem =>
          isMessageItem(item) &&
          item.role === "assistant" &&
          typeof item.stream_message_id === "string" &&
          item.stream_message_id.length > 0,
      )
      .map((item) => item.stream_message_id!),
  );
}

/** Remove provisional previews whose authoritative snapshot item is present. */
function withoutNativePreviews(blocks: AnyBlock[], messageIds: Set<string>): AnyBlock[] {
  if (messageIds.size === 0) return blocks;
  return blocks.filter((block) => {
    const itemId = block.ctx.itemId;
    return (
      !itemId?.startsWith(LIVE_ITEM_PREFIX) ||
      !messageIds.has(itemId.slice(LIVE_ITEM_PREFIX.length))
    );
  });
}

/** A completed item supersedes interrupted previews; never guess by text. */
function withoutInterruptedNativePreviews(
  blocks: AnyBlock[],
  ignoredMessages: Set<string>,
): AnyBlock[] {
  if (
    !blocks.some(
      (block) =>
        isLiveProvisionalBlock(block) && block.type === "text_done" && block.previewInterrupted,
    )
  ) {
    return blocks;
  }
  for (const block of blocks) {
    if (isLiveProvisionalBlock(block)) ignoreLivePreview(block, ignoredMessages);
  }
  return blocks.filter((block) => !isLiveProvisionalBlock(block));
}

/**
 * Build a provisional in-flight assistant-text block for live streaming.
 *
 * Shaped like a finalized `text_done` so the existing renderer draws it
 * as assistant text, and keyed with a synthetic `live:<messageId>` id
 * so it can be removed when the authoritative item lands.
 *
 * `responseId` is the LIVE TURN's id whenever one is streaming, so the
 * preview groups into that turn's bubble (`walkBubbles` groups by
 * response id). Giving it a synthetic id instead split one native turn
 * into several fragment bubbles while streaming that merged back into
 * one on reload — so a turn rendered differently live vs. reloaded, no
 * fragment had the process-plus-answer shape the "Worked for" fold
 * needs, and shifting fragment boundaries made the fold flicker. Falls
 * back to the synthetic id when no turn is streaming (a preview that
 * arrives before the turn's id is known must not join the PREVIOUS
 * turn's bubble).
 *
 * :param itemId: the provisional id, e.g. ``"live:2ca51d97-..."``.
 * :param text: the text accumulated so far, e.g. ``"Hello"``.
 * :param responseId: the live turn's id, or `itemId` when none.
 * :returns: a `TextDone` block ready to push into `blocks`.
 */
function makeLiveTextBlock(
  itemId: string,
  text: string,
  responseId: string,
  streamIndex?: number,
): TextDone {
  return {
    type: "text_done",
    // ``timestamp`` matches the reducer's monotonic source (not wall
    // clock); it is an ordering hint, not a displayed date.
    ctx: {
      agent: null,
      depth: 0,
      turn: 0,
      timestamp: performance.now() / 1000,
      responseId,
      itemId,
    },
    fullText: text,
    hasCodeBlocks: text.includes("```"),
    ...(streamIndex !== undefined ? { streamIndex } : {}),
  };
}

/** One native live-stream chunk awaiting its frame's commit. */
interface LiveDeltaChunk {
  delta: string;
  index?: number;
}

/**
 * Fold one streamed chunk into its in-flight preview block in `blocks`.
 *
 * The streamed text lives in `blocks` (not a separate lane) as a
 * provisional `text_done` block keyed `live:<messageId>`, inserted at the
 * position the first chunk arrived. The authoritative `text_done` removes
 * this provisional block before following the normal committed-item path.
 *
 * The server reconciles and deduplicates chunks, so each received delta is
 * appended directly.
 *
 * :param blocks: the current blocks.
 * :param activeResponse: the live turn, whose id a new preview joins.
 * :param itemId: the provisional id, e.g. ``"live:2ca51d97-..."``.
 * :param chunk: incremental text for this chunk and its stream index.
 * :returns: the new blocks, or `blocks` itself when the chunk is ignored.
 */
function foldLiveDelta(
  blocks: AnyBlock[],
  activeResponse: ActiveResponse | null,
  itemId: string,
  { delta, index }: LiveDeltaChunk,
): AnyBlock[] {
  const at = blocks.findIndex((b) => b.ctx.itemId === itemId);
  if (at === -1) {
    const responseId = activeResponse?.state === "streaming" ? activeResponse.responseId : itemId;
    return [...blocks, makeLiveTextBlock(itemId, delta, responseId, index)];
  }
  const existing = blocks[at]!;
  if (existing.type !== "text_done") return blocks;
  const fullText = existing.fullText + delta;
  const next = blocks.slice();
  const missedChunk =
    index !== undefined && existing.streamIndex !== undefined && index > existing.streamIndex + 1;
  next[at] = {
    ...existing,
    fullText,
    hasCodeBlocks: fullText.includes("```"),
    ...(index !== undefined ? { streamIndex: index } : {}),
    ...(missedChunk ? { previewInterrupted: true } : {}),
  };
  return next;
}

/**
 * Fold a message's buffered chunks into its preview in one store commit.
 *
 * :param set: store setter.
 * :param messageId: vendor's stable per-message id.
 * :param chunks: the message's chunks in arrival order.
 * :returns: nothing; mutates `blocks` in the store.
 */
function applyLiveDeltas(set: Setter, messageId: string, chunks: LiveDeltaChunk[]): void {
  const itemId = LIVE_ITEM_PREFIX + messageId;
  set((s) => {
    const blocks = chunks.reduce(
      (acc, chunk) => foldLiveDelta(acc, s.activeResponse, itemId, chunk),
      s.blocks,
    );
    if (blocks === s.blocks) return {};
    const startupPatch = chunks.some((chunk) => chunk.delta.length > 0)
      ? {
          mcpStartup: null,
          mcpStartupLaunch: { ...s.mcpStartupLaunch, dismissed: true },
        }
      : {};
    return { ...startupPatch, blocks };
  });
}

/**
 * Per-stream buffer that coalesces native live deltas into one commit.
 *
 * `queue` holds a chunk until `drain` folds every buffered message into
 * `blocks`, and reports a message's first chunk so its preview can paint
 * without waiting a frame. A drain skips messages ignored or conversations
 * disposed since their chunks arrived, so a late frame cannot recreate a
 * removed preview. `close` drains one last time and ignores later drains; it
 * runs when the stream's binding is aborted, before e.g. a retry drops its
 * previews, so the replaced pump cannot recreate one from its buffered tail.
 */
interface LiveDeltaBuffer {
  queue: (messageId: string, chunk: LiveDeltaChunk) => boolean;
  drain: () => void;
  close: () => void;
}

function createLiveDeltaBuffer(
  id: string,
  ignored: Set<string>,
  set: Setter,
  signal: AbortSignal,
): LiveDeltaBuffer {
  const pending = new Map<string, LiveDeltaChunk[]>();
  const seen = new Set<string>();
  let closed = false;
  const drain = (): void => {
    if (closed || pending.size === 0) return;
    const batch = [...pending];
    pending.clear();
    if (isConversationDisposed(id)) return;
    for (const [messageId, chunks] of batch) {
      if (!ignored.has(messageId)) applyLiveDeltas(set, messageId, chunks);
    }
  };
  const close = (): void => {
    drain();
    closed = true;
    signal.removeEventListener("abort", close);
  };
  signal.addEventListener("abort", close);
  return {
    queue(messageId, chunk) {
      const chunks = pending.get(messageId);
      if (chunks) chunks.push(chunk);
      else pending.set(messageId, [chunk]);
      if (seen.has(messageId)) return false;
      seen.add(messageId);
      return true;
    },
    drain,
    close,
  };
}

/** Append live output to the matching in-progress tool execution. */
function applyLiveToolOutputDelta(set: Setter, callId: string, delta: string): void {
  set((s) => {
    const at = s.blocks.findIndex(
      (b): b is ToolGroup =>
        b.type === "tool_group" && b.executions.some((execution) => execution.callId === callId),
    );
    if (at === -1) return {};
    const group = s.blocks[at] as ToolGroup;
    const executions = group.executions.map((execution) =>
      execution.callId === callId
        ? { ...execution, output: (execution.output ?? "") + delta }
        : execution,
    );
    const next = s.blocks.slice();
    next[at] = { ...group, executions };
    return { blocks: next };
  });
}

/**
 * Restore the "mid-turn" signal after a stray `completed` edge.
 *
 * A live delta proves the turn is still going even though something flipped
 * `activeResponse` to `completed` (a stray idle edge, an out-of-order status).
 * Reopen it to streaming and restore `sessionStatus: "running"` so send-gating
 * queues instead of firing into the live turn and the Working indicator returns
 * before the next `running` edge. Local `status` is left alone — it means "this
 * client's send is in flight", which is false for cross-client / TUI turns.
 */
export function reviveStrayCompletedResponse(set: Setter): void {
  set((s) => {
    if (s.activeResponse?.state !== "completed") return {};
    if (isStaleCompletedResponse(s)) return {};
    return {
      activeResponse: { ...s.activeResponse, state: "streaming" },
      sessionStatus: "running",
    };
  });
}

/**
 * Commit buffered native live deltas before any other event takes effect,
 * so session edges and items see the preview text that arrived before them.
 */
async function* drainLiveDeltasBeforeOtherEvents(
  events: AsyncIterable<StreamEvent>,
  live: LiveDeltaBuffer,
): AsyncIterable<StreamEvent> {
  for await (const ev of events) {
    if (ev.type !== "text_delta" || ev.messageId === undefined) live.drain();
    yield ev;
  }
}

/**
 * Wrap a parsed event stream, diverting terminal-observed live deltas.
 *
 * A `text_delta` carrying a `messageId` is native live streaming:
 * it is queued in `live` for the next frame's commit into its provisional
 * preview block in `blocks` (see `foldLiveDelta`) and NOT yielded
 * downstream, because the `BlockStream` reducer's response-scoped text
 * path would otherwise emit a stray bubble
 * (these deltas carry no response id and their authoritative text arrives
 * as a separate committed item). Every other event passes through
 * untouched.
 *
 * :param events: upstream parsed events (already session-tapped).
 * :param id: the conversation this pump is bound to; a late delta from a
 *     switched-away stream is dropped rather than mutating state.
 * :param ignored: message ids suppressed because their scheduled-wake
 *     deltas arrived before the new turn was named.
 * :param set: store setter.
 * :param get: store getter.
 * :param live: buffer the deltas wait in until `requestFrame`'s commit.
 * :param requestFrame: schedules the frame that drains `live`.
 * :returns: events with native live deltas removed.
 */
async function* tapLiveDeltas(
  events: AsyncIterable<StreamEvent>,
  id: string,
  ignored: Set<string>,
  set: Setter,
  get: Getter,
  live: LiveDeltaBuffer,
  requestFrame: () => void,
): AsyncIterable<StreamEvent> {
  for await (const ev of events) {
    if (ev.type === "message_done" && ev.messageId !== undefined) {
      ignored.add(ev.messageId);
    }
    if (ev.type === "text_delta" && ev.messageId !== undefined) {
      if (!isConversationDisposed(id) && !ignored.has(ev.messageId)) {
        // An unnamed scheduled wake must not preview into a completed turn.
        // A running snapshot proves work resumed even if the restarted server
        // lost its active response id; its preview gets a synthetic bubble.
        if (isStaleCompletedResponse(get()) && get().sessionStatus !== "running") {
          ignored.add(ev.messageId);
          continue;
        }
        // A message's first and final chunks paint at once; the rest batch per frame.
        const first = live.queue(ev.messageId, { delta: ev.delta, index: ev.index });
        if (first || ev.final === true) live.drain();
        else requestFrame();
      }
      continue;
    }
    if (ev.type === "tool_output_delta") {
      if (!isConversationDisposed(id) && !isStaleCompletedResponse(get())) {
        reviveStrayCompletedResponse(set);
        applyLiveToolOutputDelta(set, ev.callId, ev.delta);
      }
      continue;
    }
    if (
      (ev.type === "text_delta" || ev.type === "reasoning_delta") &&
      !isConversationDisposed(id)
    ) {
      reviveStrayCompletedResponse(set);
    }
    yield ev;
  }
}

/**
 * Attribute the trailing run of turn-id-less blocks to a just-started turn.
 *
 * A native harness sends no `response.created`, and codex opens its
 * reasoning block a couple of seconds BEFORE the `running` status edge
 * that carries the turn id — so those blocks are stamped with an empty
 * id. `walkBubbles` groups by response id, so they render as a bubble of
 * their own next to the turn's committed items instead of inside it.
 * Only the trailing empty-id run is adopted, so nothing older moves.
 *
 * @returns the rewritten blocks, or `null` when nothing needed adopting.
 */
export function adoptTrailingUnattributedBlocks(
  blocks: AnyBlock[],
  responseId: string,
): AnyBlock[] | null {
  let start = blocks.length;
  while (start > 0 && blocks[start - 1]!.ctx.responseId === "") start -= 1;
  if (start === blocks.length) return null;
  const next = blocks.slice();
  for (let i = start; i < next.length; i += 1) {
    const b = next[i]!;
    next[i] = { ...b, ctx: { ...b.ctx, responseId } };
  }
  return next;
}

/**
 * Assign visible "Compacting…" spinners to the starting turn, because
 * compaction progress can arrive before the turn that compacts is dispatched.
 *
 * @returns the rewritten blocks, or `null` when nothing needed adopting.
 */
export function adoptCompactionSpinners(blocks: AnyBlock[], responseId: string): AnyBlock[] | null {
  const foreign = (b: AnyBlock) =>
    b.type === "compaction_loading" && b.ctx.responseId !== responseId;
  if (!blocks.some(foreign)) return null;
  return blocks.map((b) => (foreign(b) ? { ...b, ctx: { ...b.ctx, responseId } } : b));
}

/**
 * Remove "Compacting…" spinners owned by the just-settled turn; a lost
 * compaction terminal is not replayed.
 *
 * @returns the remaining blocks, or `null` when the turn owned no spinner.
 */
export function withoutSettledCompactionSpinners(
  blocks: AnyBlock[],
  responseId: string,
): AnyBlock[] | null {
  const owned = (b: AnyBlock) => b.type === "compaction_loading" && b.ctx.responseId === responseId;
  if (!blocks.some(owned)) return null;
  return blocks.filter((b) => !owned(b));
}

/**
 * Apply the turn transition a status snapshot makes to the "Compacting…"
 * spinners, as the live edge it stands in for would: settling the open turn
 * retires its spinners, and revealing a newly running turn hands them to it.
 *
 * @param before The conversation's `activeResponse` before the snapshot.
 * @param after The snapshot patch's `activeResponse`; `undefined` when the
 *   snapshot left it unchanged.
 * @returns the rewritten blocks, or `null` when nothing changes.
 */
function snapshotCompactionSpinners(
  blocks: AnyBlock[],
  before: ActiveResponse | null,
  after: ActiveResponse | null | undefined,
): AnyBlock[] | null {
  if (after == null) return null;
  if (after.state === "streaming") {
    return after.responseId !== before?.responseId
      ? adoptCompactionSpinners(blocks, after.responseId)
      : null;
  }
  return before?.state === "streaming"
    ? withoutSettledCompactionSpinners(blocks, before.responseId)
    : null;
}

// How long after a terminal edge a delta still belongs to the finished
// turn. A scheduled wake (cron / wakeup fires at 60s minimum) streams
// its FIRST deltas ahead of the transcript batch that names the new
// turn; attributing those to the previous turn popped its "Worked for"
// fold open at the start of every /loop iteration.
const REVIVE_WINDOW_MS = 15_000;

/**
 * Whether the finished turn is too old for a delta to plausibly belong
 * to it — such deltas open the NEXT turn (a scheduled wake).
 */
export function isStaleCompletedResponse(s: { activeResponse: ActiveResponse | null }): boolean {
  return (
    s.activeResponse?.state === "completed" &&
    s.activeResponse.completedAt !== undefined &&
    Date.now() - s.activeResponse.completedAt > REVIVE_WINDOW_MS
  );
}

/** Elicitation ids whose verdict POST (`submitApproval`) has not returned. */
const elicitationVerdictsInFlight = new Set<string>();

/**
 * Whether a responded card may flip back to pending when the server shows
 * its prompt waiting again (a re-published request, or a reconnect
 * snapshot's pending list).
 *
 * The server adopts a stored verdict before it publishes a re-parked
 * prompt, so a prompt shown waiting after its verdict POST returned never
 * got that verdict (it landed on a replica with no waiter), or was
 * auto-cleared before the hook re-parked ("Resolved elsewhere"). While the
 * POST is in flight, the evidence may predate the verdict. Native-delivery
 * cards follow their own delivery state.
 */
function isRevivableElicitation(block: ElicitationBlock): boolean {
  if (block.status !== "responded" || block.nativeDelivery) return false;
  return (
    block.response?.action === "auto_resolved" ||
    !elicitationVerdictsInFlight.has(block.elicitationId)
  );
}

/**
 * Per conversation and elicitation id, the count of `response.elicitation_resolved`
 * events received (even when the card already shows an answer) and verdicts
 * submitted. Snapshot-driven revival compares it across its fetch, so a
 * snapshot read before the prompt was resolved, or before a newer answer,
 * cannot reopen the card.
 */
const elicitationVerdictRevisions = new Map<string, Map<string, number>>();
conversationRegistry.subscribeDisposed((id) => elicitationVerdictRevisions.delete(id));

function elicitationVerdictRevision(conversationId: string, elicitationId: string): number {
  return elicitationVerdictRevisions.get(conversationId)?.get(elicitationId) ?? 0;
}

function bumpElicitationVerdictRevision(conversationId: string, elicitationId: string): void {
  let revisions = elicitationVerdictRevisions.get(conversationId);
  if (revisions === undefined) {
    revisions = new Map();
    elicitationVerdictRevisions.set(conversationId, revisions);
  }
  revisions.set(elicitationId, (revisions.get(elicitationId) ?? 0) + 1);
}

/**
 * Snapshot-check pending evidence received while the verdict POST was in
 * flight, once the POST returns.
 */
const elicitationRechecksAfterVerdict = new Set<string>();

/**
 * Recheck answered cards a reconnect snapshot still lists but the reconcile
 * did not revive: now, or once their verdict POST returns.
 */
function queueAnsweredElicitationRechecks(
  conversationId: string,
  snapshotPending: AnyBlock[],
  blocks: AnyBlock[],
): void {
  const listed = new Set(
    snapshotPending
      .filter((b): b is ElicitationBlock => b.type === "elicitation")
      .map((b) => b.elicitationId),
  );
  for (const b of blocks) {
    if (b.type !== "elicitation" || b.status !== "responded" || b.nativeDelivery) continue;
    if (b.response?.action === "auto_resolved" || !listed.has(b.elicitationId)) continue;
    if (elicitationVerdictsInFlight.has(b.elicitationId)) {
      elicitationRechecksAfterVerdict.add(b.elicitationId);
    } else {
      void recheckAnsweredElicitation(conversationId, b.elicitationId);
    }
  }
}

/** Reopen an answered card if a fresh snapshot still lists its prompt. */
async function recheckAnsweredElicitation(
  conversationId: string,
  elicitationId: string,
): Promise<void> {
  const revisionBeforeFetch = elicitationVerdictRevision(conversationId, elicitationId);
  let session: Session;
  try {
    session = await getSessionSlim(conversationId);
  } catch {
    return;
  }
  if (isConversationDisposed(conversationId)) return;
  // A resolution event or newer answer during the fetch means the snapshot may predate it.
  if (elicitationVerdictRevision(conversationId, elicitationId) !== revisionBeforeFetch) return;
  const current = pendingElicitationBlocksFromSnapshot(session).find(
    (b): b is ElicitationBlock => b.type === "elicitation" && b.elicitationId === elicitationId,
  );
  if (current) revivePendingElicitationBlock(setterFor(conversationId), elicitationId, current);
}

/**
 * Flip a responded ApprovalCard back to answerable, in place, when the
 * server re-publishes `response.elicitation_request` for its id; see
 * `isRevivableElicitation` for which cards qualify.
 */
function revivePendingElicitationBlock(
  set: Setter,
  elicitationId: string,
  incoming: ElicitationBlock,
): void {
  set((s) => {
    const idx = s.blocks.findIndex(
      (b) => b.type === "elicitation" && b.elicitationId === elicitationId,
    );
    if (idx === -1) return {};
    const target = s.blocks[idx] as ElicitationBlock;
    if (target.nativeDeliveryResolved) return {};
    if (incoming.nativeDelivery) {
      if (target.status === "responded" && target.response?.action !== "auto_resolved") return {};
      const updated = { ...incoming, ctx: target.ctx };
      return { blocks: [...s.blocks.slice(0, idx), updated, ...s.blocks.slice(idx + 1)] };
    }
    // A reused id carrying a different Codex command request replaces the card,
    // including a pending card or one with an in-flight verdict for the old request.
    const changedCodexRequest =
      incoming.codexCommand?.requestFingerprint &&
      incoming.codexCommand.requestFingerprint !== target.codexCommand?.requestFingerprint;
    if (changedCodexRequest) {
      const updated: ElicitationBlock = {
        ...incoming,
        ctx: target.ctx,
        status: "pending",
        response: null,
      };
      return { blocks: [...s.blocks.slice(0, idx), updated, ...s.blocks.slice(idx + 1)] };
    }
    if (!isRevivableElicitation(target)) return {};
    // Rebuilt from the incoming request: a recurring id can carry a different
    // request, and the reopened card must show what an answer would approve.
    const updated: ElicitationBlock = {
      ...incoming,
      ctx: target.ctx,
      status: "pending",
      response: null,
    };
    return { blocks: [...s.blocks.slice(0, idx), updated, ...s.blocks.slice(idx + 1)] };
  });
}

// agent_run / tool_call / create_session telemetry is emitted from this pump's
// live reduce-loop (see `onResponseStart` / `onResponseEnd` / `onLiveBlock` in
// `interactionTelemetry.ts`) — the one place each stream frame is seen once,
// live, in order. Create sites call `markSessionCreated`. `approval` above stays
// a direct emit — it has no stream lifecycle.

export async function pumpStreamEvents(
  id: string,
  body: ReadableStream<Uint8Array>,
  controller: AbortController,
  set: Setter,
  get: Getter,
  scheduler: FrameScheduler = createRafScheduler(),
  ignoredMessages: Set<string> = new Set<string>(),
): Promise<StreamEndReason> {
  const stream = new BlockStream();
  const sseResult: SseStreamResult = { sawDone: false };
  // Native live deltas commit once per frame with the buffered blocks below.
  const live = createLiveDeltaBuffer(id, ignoredMessages, set, controller.signal);
  const rawEvents = drainLiveDeltasBeforeOtherEvents(parseSseStream(body, sseResult), live);
  // Blocks awaiting their coalesced flush; `seenItemIds` dedupes against
  // both committed and still-buffered blocks. Lives for the whole stream
  // (one SSE connection); bounded by item count like `blocks` itself.
  const buffer: AnyBlock[] = [];
  const seenItemIds = new Set<string>();
  // Tap the raw event stream for `session.*` side effects (sessionStatus,
  // pending-message promotion, interrupted decoration) before handing it
  // to the BlockStream reducer. The reducer is intentionally pure
  // (block factory) — session-scoped state lives on the store, not in
  // the reducer's internal state. See migration plan §5.3.
  // Ignore the rest of messages whose previews are stale or already replaced
  // by authoritative items, so late transport delivery cannot recreate them.
  const events = tapLiveDeltas(
    tapSessionEvents(
      rawEvents,
      id,
      (elicitationId) => {
        // A fast native approval can resolve in the few milliseconds between
        // the reducer yielding its card and the next animation-frame flush.
        // `handleSessionEvent` can only update committed blocks, so settle the
        // buffered copy here instead of dropping that resolved edge.
        const at = buffer.findIndex(
          (block) =>
            block.type === "elicitation" &&
            block.elicitationId === elicitationId &&
            block.status === "pending",
        );
        if (at === -1) return;
        const target = buffer[at] as ElicitationBlock;
        buffer[at] = {
          ...target,
          status: "responded",
          response: { action: "auto_resolved" },
        };
      },
      () => {
        // Commit what the stream emitted before a turn edge applies, so the
        // edge's adoption and cleanup (e.g. of a "Compacting…" spinner) see it.
        flush();
      },
    ),
    id,
    ignoredMessages,
    set,
    get,
    live,
    () => scheduler.schedule(() => flush()),
  );
  // First content block of each response flushes synchronously (snappy
  // first-token paint); the rest batch.
  let paintedFirstContent = false;

  // Drain the buffer (+ optional trailing block) into one `blocks` append,
  // applying any sidecar state in the same commit. No-ops if switched away.
  const flush = (trailing?: AnyBlock, extra?: Partial<ChatState>): void => {
    scheduler.cancel();
    // Buffered live previews commit ahead of the buffered blocks.
    live.drain();
    if (isConversationDisposed(id)) {
      buffer.length = 0;
      return;
    }
    const batch = trailing !== undefined ? [...buffer, trailing] : [...buffer];
    buffer.length = 0;
    if (batch.length === 0) {
      if (extra !== undefined) set(extra);
      return;
    }
    set((s) => {
      // Re-check itemIds at commit time: a snapshot merge can insert an
      // item while it sits in this buffer (merges read only state.blocks),
      // and appending the buffered copy would double-render it. ItemId-less
      // blocks skip the check, so pure token batches stay cheap.
      let fresh = batch;
      if (batch.some((b) => b.ctx.itemId)) {
        const committed = new Set(
          s.blocks.map((b) => b.ctx.itemId).filter((iid): iid is string => Boolean(iid)),
        );
        fresh = batch.filter((b) => !b.ctx.itemId || !committed.has(b.ctx.itemId));
      }
      // Same commit-time recheck for elicitations, keyed by
      // elicitationId: the reconnect reconcile can append the
      // snapshot's copy of a prompt while the live block sits in this
      // buffer.
      if (fresh.some((b) => b.type === "elicitation")) {
        const committedElicitations = new Set(
          s.blocks
            .filter((b): b is ElicitationBlock => b.type === "elicitation")
            .map((b) => b.elicitationId),
        );
        fresh = fresh.filter(
          (b) => b.type !== "elicitation" || !committedElicitations.has(b.elicitationId),
        );
      }
      if (fresh.length === 0) return extra ?? {};
      // Only newly accepted text counts, not snapshot hydration or duplicates.
      const hasAssistantText = fresh.some((b) =>
        b.type === "text_chunk"
          ? b.text.length > 0
          : b.type === "text_done" && b.fullText.length > 0,
      );
      return {
        ...(extra ?? {}),
        ...(hasAssistantText
          ? {
              mcpStartup: null,
              mcpStartupLaunch: { ...s.mcpStartupLaunch, dismissed: true },
            }
          : {}),
        blocks: [...s.blocks, ...fresh],
      };
    });
  };

  // Delta-streamed reasoning renders before its persisted item exists, and that item only
  // closes the section. Record the item on the section's opening block so undelivered
  // placement can find the thought, without rendering it twice.
  const stampStreamedReasoning = (itemId: string, responseId: string): void => {
    const unstamped = (block: AnyBlock | undefined): block is ReasoningStartBlock =>
      block?.type === "reasoning_start" &&
      !block.ctx.itemId &&
      !block.streamedItemId &&
      block.ctx.responseId === responseId;
    const names = (block: AnyBlock) => itemIdsShownBy(block).includes(itemId);
    if (buffer.some(names) || get().blocks.some(names)) return;
    const buffered = buffer.findLastIndex(unstamped);
    const opener = buffer[buffered];
    if (unstamped(opener)) {
      buffer[buffered] = { ...opener, streamedItemId: itemId };
      return;
    }
    // A mirrored thought has no streamed section to record; skip the store write.
    if (!get().blocks.some(unstamped)) return;
    set((s) => {
      const at = s.blocks.findLastIndex(unstamped);
      const committed = s.blocks[at];
      if (!unstamped(committed)) return {};
      const next = s.blocks.slice();
      next[at] = { ...committed, streamedItemId: itemId };
      return { blocks: next };
    });
  };
  async function* withStreamedReasoningIds(
    source: AsyncIterable<StreamEvent>,
  ): AsyncIterable<StreamEvent> {
    for await (const event of source) {
      if (event.type === "reasoning_done" && event.itemId && event.responseId) {
        stampStreamedReasoning(event.itemId, event.responseId);
      }
      yield event;
    }
  }

  try {
    for await (const block of stream.reduce(withStreamedReasoningIds(events))) {
      if (controller.signal.aborted) return "aborted";
      if (isConversationDisposed(id)) return "switched";

      if (block.type === "response_start") {
        // New response: force-flush whatever is buffered, then land the
        // marker + lifecycle in one commit. Reset the first-paint latch.
        paintedFirstContent = false;
        // agent_run start. This is the live turn edge — a revive reopens the
        // turn via `set()` and emits no `response_start`, so it never double-opens.
        onResponseStart(id, block.responseId);
        if (supersedesPendingStop(id, block.responseId)) {
          cancelPendingInterrupt(id);
          set({ stopRequested: false });
        } else {
          adoptPendingStopTurn(id, block.responseId);
        }
        flush(block, {
          activeResponse: { responseId: block.responseId, state: "streaming", error: null },
          status: "streaming",
        });
        const adopted = adoptCompactionSpinners(get().blocks, block.responseId);
        if (adopted !== null) set({ blocks: adopted });
        continue;
      }

      if (
        block.type === "text_done" &&
        block.ctx.itemId &&
        !isLiveProvisionalBlock(block) &&
        get().isNativeTerminalSession &&
        get().blocks.some(
          (candidate) =>
            isLiveProvisionalBlock(candidate) &&
            candidate.type === "text_done" &&
            candidate.previewInterrupted,
        )
      ) {
        flush();
        set((s) => {
          const blocks = withoutInterruptedNativePreviews(s.blocks, ignoredMessages);
          return blocks === s.blocks ? {} : { blocks };
        });
        // The in-band item is already authoritative; also reconcile any
        // other persisted items whose live event was missed in the gap.
        void reconcileOnReconnect(id, set, get, ignoredMessages);
      }

      // Native preview cleanup must run before the generic dedup below:
      // when a snapshot merge (reconnect/rebind) inserted this
      // authoritative item while its `live:*` preview was still on
      // screen, the dedup alone would drop the event and strand the
      // preview as a trailing duplicate of the assistant text. Remove
      // the oldest preview, then fall through so the dedup skips the
      // event as before.
      if (
        block.type === "text_done" &&
        block.ctx.itemId &&
        get().isNativeTerminalSession &&
        (seenItemIds.has(block.ctx.itemId) ||
          get().blocks.some((b) => b.ctx.itemId === block.ctx.itemId))
      ) {
        const provIdx = get().blocks.findIndex(isLiveProvisionalBlock);
        if (provIdx !== -1) {
          ignoreLivePreview(get().blocks[provIdx], ignoredMessages);
          flush();
          set((s) => {
            const at = s.blocks.findIndex(isLiveProvisionalBlock);
            if (at === -1) return {};
            const next = s.blocks.slice();
            next.splice(at, 1);
            return { blocks: next };
          });
        }
      }

      // Stream → snapshot dedup: skip if this itemId is already committed
      // or sitting unflushed in the buffer, so the renderer sees one copy.
      if (block.ctx.itemId) {
        if (seenItemIds.has(block.ctx.itemId)) continue;
        if (get().blocks.some((b) => b.ctx.itemId === block.ctx.itemId)) continue;
        seenItemIds.add(block.ctx.itemId);
      }

      // Elicitations are keyed by elicitationId, never itemId (they are
      // not persisted items), so the dedupe above can't see them. The
      // server re-publishes the same id whenever a severed harness wait
      // re-parks (hook retries reuse their id), so an already-rendered
      // id must not append a second card. A re-publish replaces a
      // buffered card; a rendered card is revived or refreshed in place.
      if (block.type === "elicitation") {
        const eid = block.elicitationId;
        const buffered = buffer.findIndex(
          (b) => b.type === "elicitation" && b.elicitationId === eid,
        );
        if (buffered !== -1) {
          buffer[buffered] = { ...block, ctx: buffer[buffered].ctx };
          continue;
        }
        if (get().blocks.some((b) => b.type === "elicitation" && b.elicitationId === eid)) {
          // Ignored while its verdict POST is in flight; re-check once it returns.
          if (elicitationVerdictsInFlight.has(eid)) elicitationRechecksAfterVerdict.add(eid);
          revivePendingElicitationBlock(set, eid, block);
          continue;
        }
      }

      if (block.type === "text_done" && block.ctx.itemId && !isLiveProvisionalBlock(block)) {
        // A persisted assistant message whose text already streamed
        // id-less this response. The relay publishes each flushed text
        // segment as `output_item.done` so clients learn its
        // store-assigned id (see `_flush_relay_text`), but by the time
        // it arrives a tool call / reasoning section has usually closed
        // the streamed text — the reducer's open-section dedupe can't
        // catch it and emits this block as a fresh copy. Stamp the id
        // onto the already-streamed `text_done` IN PLACE instead of
        // appending: the live view keeps one copy in its streamed
        // position (above the tool call), and reconnect reconciliation
        // (itemId-keyed) sees the persisted item as already rendered.
        // FIFO (findIndex): the relay flushes segments in order, so the
        // first unstamped match is the one this item persisted.
        const itemId = block.ctx.itemId;
        const matchesStreamed = (b: AnyBlock): b is TextDone =>
          b.type === "text_done" &&
          !b.ctx.itemId &&
          b.ctx.responseId === block.ctx.responseId &&
          b.fullText === block.fullText;
        const bufferAt = buffer.findIndex(matchesStreamed);
        if (bufferAt !== -1) {
          const streamed = buffer[bufferAt] as TextDone;
          buffer[bufferAt] = { ...streamed, ctx: { ...streamed.ctx, itemId } };
          continue;
        }
        if (get().blocks.some(matchesStreamed)) {
          // Commit buffered blocks first so the stamp lands on the same
          // ordering the user is looking at.
          flush();
          set((s) => {
            const at = s.blocks.findIndex(matchesStreamed);
            if (at === -1) return {};
            const streamed = s.blocks[at]!;
            const next = s.blocks.slice();
            next[at] = { ...streamed, ctx: { ...streamed.ctx, itemId } };
            return { blocks: next };
          });
          continue;
        }
        // No streamed copy to stamp (e.g. a non-streamed message):
        // fall through and append as a normal block.
      }

      if (block.type === "text_done" && get().isNativeTerminalSession) {
        const provIdx = get().blocks.findIndex(isLiveProvisionalBlock);
        if (provIdx !== -1) {
          ignoreLivePreview(get().blocks[provIdx], ignoredMessages);
          // The done item has no message id. Native messages are sequential,
          // so remove the oldest preview and let the committed item follow
          // the normal reducer path.
          flush();
          set((s) => {
            const at = s.blocks.findIndex(isLiveProvisionalBlock);
            if (at === -1) return {};
            const next = s.blocks.slice();
            next.splice(at, 1);
            return { blocks: next };
          });
          paintedFirstContent = false;
        }
      }

      if (block.type === "response_end") {
        // Force-flush buffer + marker before the terminal side effects so
        // the bubble's final content commits with its lifecycle transition.
        flush(block);
        // Ignore a terminal for a response that is NOT the currently-active
        // one. A native-terminal harness (e.g. hermes-native) can emit an
        // empty runner wrapper response that completes AFTER the forwarder's
        // per-turn id has already taken over `activeResponse`; applying this
        // stale terminal would downgrade the live turn to "completed" (its
        // tool cards stop streaming), flip the session to idle, and prune the
        // in-flight preview — the first-turn "no spinner" bug. On a matching
        // (or absent) active response this is the normal terminal path.
        const active = get().activeResponse;
        const endedId = block.response?.id || block.ctx?.responseId || "";
        if (active !== null && active.responseId !== endedId) {
          continue;
        }
        // A terminal for an already-settled (or stopped) turn must not take a
        // spinner published after it (an idle `/compact` is stamped with it).
        const settlesTurn = endedId !== "" && (active === null || active.state === "streaming");
        // If the active response was already marked cancelled by an
        // earlier `session.interrupted`, keep that. Session events
        // are the authoritative source for user-initiated terminals.
        if (active?.state !== "cancelled") {
          const errorMsg = block.response?.error?.message ?? null;
          finalizeActive(set, block.status as ActiveResponse["state"], errorMsg);
        }
        // agent_run complete + create_session settle. Read the finalized state so
        // a `session.interrupted` cancelled (kept above) wins over block.status.
        onResponseEnd(id, endedId, get().activeResponse?.state ?? block.status);
        // Turn over: drop any provisional preview never finalized by a
        // committed item (e.g. an interrupt where the partial item lands
        // after this event, or a stream drop). Normal messages already
        // had their preview replaced when their `text_done` committed, so
        // this is usually a no-op.
        get().blocks.forEach((candidate) => ignoreLivePreview(candidate, ignoredMessages));
        set((s) => {
          const blocks = s.blocks.some(isLiveProvisionalBlock)
            ? s.blocks.filter((b) => !isLiveProvisionalBlock(b))
            : s.blocks;
          return {
            status: "idle",
            blocks:
              (settlesTurn ? withoutSettledCompactionSpinners(blocks, endedId) : null) ?? blocks,
          };
        });
        const convId = get().conversationId;
        if (convId) {
          queryClient?.invalidateQueries({ queryKey: sessionItemsQueryKey(convId) });
          // No terminals invalidation: the list is SSE-sourced (see
          // useTerminals). Its query has only an empty seed queryFn, so
          // invalidating would refetch [] and wipe the live list. The
          // session.resource.{created,deleted} deltas already keep it
          // fresh during the turn, and snapshot-on-connect re-seeds it
          // on reconnect.
        }
        continue;
      }

      // tool_call boundaries + create_session first-activity, from live blocks.
      // Only fresh (non-deduped) blocks reach here, so each is observed once;
      // history hydration takes the `reduceSync` path and never runs this loop.
      onLiveBlock(id, block);
      buffer.push(block);
      if (!paintedFirstContent) {
        // First content of the response — paint it immediately so the
        // user sees the first token without waiting a frame.
        paintedFirstContent = true;
        flush();
      } else {
        scheduler.schedule(() => flush());
      }
    }
    // The byte stream ended. Commit the buffered tail before `finally`
    // clears it, so trailing tokens aren't lost (no-op after a normal
    // `response_end`, which already drained the buffer). Whether this was
    // a deliberate server close (`[DONE]`) or a transport drop without it
    // (idle proxy disconnect / the Apps ~5-min cap) decides reconnection.
    flush();
    return sseResult.sawDone ? "server_closed" : "dropped";
  } catch (err) {
    if (err instanceof Error && err.name === "AbortError") return "aborted";
    if (isConversationDisposed(id)) return "switched";
    // A reader/parse error (e.g. net::ERR_HTTP2_PROTOCOL_ERROR from the
    // ingress resetting the stream). Commit the tail and report a drop;
    // the reconnect loop re-subscribes rather than marking the turn
    // failed, so a routine recycle stays invisible.
    flush();
    return "dropped";
  } finally {
    // Commit buffered live text, including after a reconnect's attempt abort.
    live.close();
    // Drop any pending frame + its buffered blocks so a queued flush
    // can't apply this stream's blocks after switchTo bound another.
    // `abortController` lifecycle is owned by `startStreamPump`'s loop,
    // not here — it must survive across reconnect attempts.
    scheduler.cancel();
    buffer.length = 0;
  }
}

function isHumanAuthoredInput(event: SessionInputConsumedEvent): boolean {
  return Boolean(event.createdBy || event.data.user_authored === true || event.clearedPendingId);
}

/**
 * Extract a typed `MessageContentBlock[]` from a cross-client
 * `session.input.consumed` event whose payload is a user message.
 * Returns `null` if the event does not describe a user message.
 */
function userContentFromEvent(event: SessionInputConsumedEvent): MessageContentBlock[] | null {
  if (event.itemType !== "message") return null;
  if (event.data.role !== "user") return null;
  const raw = event.data.content;
  if (!Array.isArray(raw)) return null;
  const content = raw.filter(
    (b): b is MessageContentBlock =>
      typeof b === "object" &&
      b !== null &&
      "type" in b &&
      (b.type === "input_text" || b.type === "input_image" || b.type === "input_file"),
  );
  if (event.isMeta !== true && isHumanAuthoredInput(event)) return content;
  // A Claude background-task wake is hidden context (`is_meta`) that still
  // has to start a new turn on screen: render it as a system marker. Every
  // other meta message (injected skill text) stays hidden.
  const marker = taskNotificationMarkerContent(content);
  if (marker !== null) return marker;
  if (event.isMeta === true) return null;
  return content;
}

export function hasCommittedItem(blocks: AnyBlock[], itemId: string): boolean {
  return itemId !== "" && blocks.some((block) => block.ctx.itemId === itemId);
}

/**
 * Whether a committed item proves a failed send was delivered.
 *
 * The item under the send's stable id must be in `blocks`, and the server must
 * not have refused the send: a refused message is persisted too, so its
 * presence in the transcript says nothing about the runner having taken it
 * (see `retractDeliveredSendDraft`). Nor is an unsettled draft proven: the item
 * it sees may predate the verdict (see `failedSendDraft.unsettled`).
 *
 * @param blocks - The conversation's rendered blocks.
 * @param draft - The failed send's stable id and what is known of its fate.
 * @returns `true` when restoring the draft would prime a duplicate send.
 */
export function committedItemProvesDelivery(
  blocks: AnyBlock[],
  draft: { stableId?: string; serverRefused?: boolean; unsettled?: boolean },
): boolean {
  return (
    draft.stableId !== undefined &&
    draft.serverRefused !== true &&
    draft.unsettled !== true &&
    hasCommittedItem(blocks, draft.stableId)
  );
}

/**
 * Whether a resend matches the restored failed-send draft exactly.
 *
 * Only then may it reuse the draft's stable id: the server dedupes a repeated
 * id to the item already persisted, so changed text, reply metadata or
 * attachments must go out under a fresh id.
 *
 * @param restored - The restored draft being tracked, if any.
 * @param stableId - The retry id about to be reused.
 * @param text - Outgoing text.
 * @param files - Outgoing attachments.
 * @param replyDraft - Outgoing reply metadata.
 * @returns `true` when nothing differs, or when no draft is tracked for the id.
 */
export function restoredSendDraftUnchanged(
  restored: ConversationState["restoredSendDraft"],
  stableId: string,
  text: string,
  files: File[] | undefined,
  replyDraft: StoredReplyDraft | undefined,
): boolean {
  if (restored === null || restored.stableId !== stableId) return true;
  const outgoing = files ?? [];
  return (
    restored.text === text &&
    outgoing.length === restored.files.length &&
    outgoing.every((file) => restored.files.includes(file)) &&
    JSON.stringify(restored.replyDraft ?? null) === JSON.stringify(replyDraft ?? null)
  );
}

/**
 * Consume a session's failed send once, retaining retry identity only when restored.
 * `appendsRecovered`: the composer adds a recovered send after its newer input.
 */
export function takeFailedSendDraft(
  conversationId: string,
  hasDraft: boolean,
  appendsRecovered = false,
) {
  const state = setterForState(conversationId);
  const failed = state?.failedSendDraft;
  if (!state || !failed || failed.conversationId !== conversationId) return null;
  const delivered = committedItemProvesDelivery(state.blocks, failed);
  // Added after newer input, the text goes out as a new message.
  const appended = hasDraft && appendsRecovered && failed.recovered === true;
  const restore = (!hasDraft || appended) && !delivered;
  const tracked = restore && !appended;
  const patch: Partial<ConversationState> = { failedSendDraft: null };
  if (!delivered) patch.pendingRetryStableId = tracked ? (failed.stableId ?? null) : null;
  // A discarded failure must not untrack an earlier draft still in the composer.
  if (tracked && failed.stableId)
    patch.restoredSendDraft = {
      conversationId,
      stableId: failed.stableId,
      text: failed.text,
      files: failed.files,
      replyDraft: failed.replyDraft,
      serverRefused: failed.serverRefused,
      delivered: false,
    };
  setterFor(conversationId)(patch);
  return restore ? failed : null;
}

/**
 * Retract a failed-send draft once its message is proven delivered.
 *
 * A committed item under the send's `stable_id` means the POST reached the
 * server. Clears an un-restored draft, flips a restored one to `delivered` so
 * the composer drops its text, and stops the next send from reusing the id
 * (the store would dedupe it away).
 *
 * The server persists before it forwards, so a persisted item alone does not
 * prove the runner took the message. `"persisted"` proof (a reconnect
 * snapshot or window rehydrate) therefore retracts only a draft whose send
 * got no server answer: the acknowledgement was lost and the item is its
 * durable trace. A draft the server refused (`serverRefused`) keeps its text
 * and retry id until a live `"consumed"` acknowledgement, which the server
 * publishes only after a successful forward.
 *
 * @param s - The conversation's state.
 * @param committedItemIds - Item ids just committed (live event or snapshot).
 * @param proof - `"consumed"` for a `session_input_consumed` event,
 *   `"persisted"` for items read back from a snapshot.
 * @returns The state patch, empty when nothing matches.
 */
function retractDeliveredSendDraft(
  s: ChatState,
  committedItemIds: ReadonlySet<string>,
  proof: "consumed" | "persisted",
): Partial<ChatState> {
  const patch: Partial<ChatState> = {};
  type Tracked = { stableId?: string; serverRefused?: boolean } | null;
  const delivered = (draft: Tracked): boolean => {
    const stableId = draft?.stableId;
    if (stableId === undefined || !committedItemIds.has(stableId)) return false;
    return proof === "consumed" || draft?.serverRefused !== true;
  };
  if (delivered(s.failedSendDraft)) {
    patch.failedSendDraft = null;
  }
  if (
    s.restoredSendDraft !== null &&
    !s.restoredSendDraft.delivered &&
    delivered(s.restoredSendDraft)
  ) {
    patch.restoredSendDraft = { ...s.restoredSendDraft, delivered: true };
  }
  // The retry id belongs to the restored draft it came from, so a refused
  // send keeps it: an untouched resend must still dedupe against the item.
  const retryId = s.pendingRetryStableId;
  if (retryId !== null) {
    const owner =
      s.restoredSendDraft?.stableId === retryId ? s.restoredSendDraft : { stableId: retryId };
    if (delivered(owner)) patch.pendingRetryStableId = null;
  }
  return patch;
}

/**
 * {@link sendVerdictFromServer}, bounded by a read timeout and the send's own signal.
 *
 * @returns `"refused"` or `"delivered"`, or `null` when the read fails, times out or aborts.
 */
async function boundedSendVerdict(
  sessionId: string,
  stableId: string,
  signal?: AbortSignal,
): Promise<"refused" | "delivered" | null> {
  try {
    return await unlessAborted(
      withReadTimeout((timeout) => sendVerdictFromServer(sessionId, stableId, timeout)),
      signal,
    );
  } catch {
    return null;
  }
}

/**
 * The send a previous page of this tab left unanswered, as a failed-send draft.
 *
 * `send` records each message's text before its POST and drops it once the
 * POST settles. A record found on a cold bind therefore comes from a page that
 * reloaded or closed mid-send, e.g. while the server held the POST for a
 * sandbox wake, which persists nothing until the wake ends. Only the sender
 * gets the text back, and only if the snapshot holds no item under its stable
 * id or a terminal input's submission identity. Matching text is no proof:
 * another message can say the same thing. Messages the
 * page still held in its queue come back the same way, joined after any such send.
 *
 * @param conversationId - The session being bound.
 * @param items - The snapshot's committed items.
 * @returns The draft to restore, or `null`.
 */
function unsentSendToRestore(
  conversationId: string,
  items: readonly ConversationItem[],
): ConversationState["failedSendDraft"] {
  // A send still open in this tab, or a message parked on its bubble, owns its own record.
  const current = conversationRegistry.peek(conversationId)?.getState();
  const parkedHere = current?.failedUploads ?? [];
  const unsent = peekUnsentSends(conversationId).filter(
    (record) =>
      !inFlightSends.has(record.stableId) &&
      !parkedHere.some((p) => p.uploadFailure?.stableId === record.stableId),
  );
  // Messages this page still queues aren't lost; only a reload empties the queue.
  const queuedHere = new Set(useChatStore.getState().queuedMessages.map((m) => m.stableId));
  const stored = peekQueuedSends(conversationId);
  const queued = stored.filter((send) => !queuedHere.has(send.stableId));
  if (unsent.length === 0 && queued.length === 0) return null;
  const viewerId = getCurrentUserId();
  // The viewer can't be checked before identity resolves; try again once it does.
  if (viewerId === null) {
    restoreUnsentSendOnceIdentified(conversationId, items);
    return null;
  }
  for (const record of unsent) forgetUnsentSend(conversationId, record.stableId);
  if (queued.length > 0) {
    rememberQueuedSends(
      conversationId,
      stored.filter((send) => queuedHere.has(send.stableId)),
    );
  }
  const deliveredIds = new Set(
    items.flatMap((item) => [
      item.id,
      ...(isTerminalCommandItem(item) && item.kind === "input" && item.submission?.stable_id
        ? [item.submission.stable_id]
        : []),
    ]),
  );
  // Identity can resolve after a live acknowledgement, before its block flushes.
  for (const shell of current?.settledShellInputs ?? []) {
    if (shell.stableId) deliveredIds.add(shell.stableId);
  }
  for (const block of current?.blocks ?? []) {
    if (block.ctx.itemId) deliveredIds.add(block.ctx.itemId);
    if (block.type === "terminal_command" && block.kind === "input" && block.submission?.stableId) {
      deliveredIds.add(block.submission.stableId);
    }
  }
  const sends = [...unsent, ...queued].filter(
    // Another account may have signed in to this tab since.
    (send) => send.authorId === viewerId && !deliveredIds.has(send.stableId),
  );
  const [first] = sends;
  if (first === undefined) return null;
  // Joined as drafts, not text, so each message keeps its reply cards.
  const joined = sends
    .map((send) => restoreReplyDraft(send.text, send.replyDraft))
    .reduce(appendReplyDraft);
  const replyDraft = snapshotReplyDraft(joined);
  return {
    conversationId,
    text: serializeReplyDraft(joined),
    files: [],
    // A resend of one message reuses its id, which the server dedupes; joined text is a new message.
    ...(sends.length === 1 ? { stableId: first.stableId } : {}),
    ...(replyDraft ? { replyDraft } : {}),
    serverRefused: false,
    recovered: true,
  };
}

/**
 * Finish a restore `unsentSendToRestore` put off until `/v1/me` names the viewer.
 * The bind has already painted, so the draft goes straight onto the session's
 * entry. Subscribing keeps a failed probe retrying.
 *
 * @param conversationId - The session whose bind put the restore off.
 * @param items - That bind's snapshot items.
 */
function restoreUnsentSendOnceIdentified(
  conversationId: string,
  items: readonly ConversationItem[],
): void {
  const unsubscribe = subscribeIdentity(() => {
    if (getCurrentUserId() === null) return;
    unsubscribe();
    // An evicted session keeps the record for its next bind.
    if (isConversationDisposed(conversationId)) return;
    const draft = unsentSendToRestore(conversationId, items);
    if (draft === null) return;
    setterFor(conversationId)((state) =>
      state.failedSendDraft === null ? { failedSendDraft: draft } : {},
    );
  });
}

/**
 * Reconcile a failed-send draft against a reconnect snapshot.
 *
 * A snapshot item under the draft's stable id proves delivery (see
 * `retractDeliveredSendDraft`) unless the snapshot also records the runner
 * refusing that send (see `snapshotRefusesSend`): the server persists the
 * rejection before answering the POST, so a refusal whose answer was lost still
 * surfaces here. Such a draft is flagged `serverRefused` and kept, text and
 * retry id included.
 *
 * @param s - The conversation's state.
 * @param itemIds - Item ids the snapshot holds.
 * @param session - The reconnect snapshot.
 * @returns The state patch, empty when nothing matches.
 */
function reconcileSendDraftWithSnapshot(
  s: ChatState,
  itemIds: ReadonlySet<string>,
  session: Session,
): Partial<ChatState> {
  if (session.lastTaskError?.code !== "runner_rejected_event") {
    return retractDeliveredSendDraft(s, itemIds, "persisted");
  }
  const refused = (stableId: string | undefined): boolean =>
    stableId !== undefined && itemIds.has(stableId) && snapshotRefusesSend(session, stableId);
  const patch: Partial<ChatState> = {};
  const failed = s.failedSendDraft;
  if (failed !== null && failed.serverRefused !== true && refused(failed.stableId)) {
    patch.failedSendDraft = { ...failed, serverRefused: true };
  }
  const restored = s.restoredSendDraft;
  if (
    restored !== null &&
    !restored.delivered &&
    restored.serverRefused !== true &&
    refused(restored.stableId)
  ) {
    patch.restoredSendDraft = { ...restored, serverRefused: true };
  }
  // Every other draft the snapshot holds an item for was delivered: the
  // rejection names a different message.
  return { ...patch, ...retractDeliveredSendDraft({ ...s, ...patch }, itemIds, "persisted") };
}

/**
 * Drop the failure cards of unanswered sends that have since committed.
 *
 * A send commits under its stable id, except on a native terminal: the mirror
 * has its own id and prepends markers for uploads, so a new message whose text
 * is otherwise the send's delivers it, one send per message. Older messages
 * don't count, as they can say the same thing. A send the snapshot records the
 * runner refusing keeps its card.
 *
 * @param blocks - The conversation's blocks.
 * @param committedIds - Ids of items known committed.
 * @param newUserTexts - Normalized texts of user messages new since the cards.
 * @param snapshot - The snapshot that supplied the commits, if any.
 * @returns `blocks` itself when no card is dropped.
 */
function withoutDeliveredSendFailureCards(
  blocks: AnyBlock[],
  committedIds: ReadonlySet<string>,
  newUserTexts: readonly string[],
  snapshot?: Session,
): AnyBlock[] {
  const unclaimedTexts = newUserTexts.map(withoutAttachedMarkers);
  const kept = blocks.filter((block) => {
    const send = block.type === "error" ? block.unansweredSend : undefined;
    if (send === undefined) return true;
    if (snapshot !== undefined && snapshotRefusesSend(snapshot, send.stableId)) return true;
    if (committedIds.has(send.stableId)) return false;
    const claimed = send.text === undefined ? -1 : unclaimedTexts.indexOf(send.text);
    if (claimed === -1) return true;
    unclaimedTexts.splice(claimed, 1);
    return false;
  });
  return kept.length === blocks.length ? blocks : kept;
}

/**
 * Build the committed user-message content from a consumed event,
 * preserving optimistic file blocks the native transcript drops.
 *
 * Native sessions' `session.input.consumed` round-trips through the
 * transcript forwarder, which carries only text — no input_image /
 * input_file. When the server content has no file blocks, prepend the
 * ones from the matched optimistic bubble so the thumbnail stays
 * visible. Falls back to the pending content when the event carries no
 * user-message payload at all.
 *
 * @param event - The consumed event.
 * @param pendingContent - Content of the optimistic bubble being promoted, or null when none matched.
 * @returns The content to commit, or null when neither source has content.
 */
function committedContentFor(
  event: SessionInputConsumedEvent,
  pendingContent: MessageContentBlock[] | null,
): MessageContentBlock[] | null {
  const serverContent = userContentFromEvent(event);
  if (!serverContent) return pendingContent;
  if (!pendingContent) return serverContent;
  const serverHasFiles = serverContent.some(
    (b) => b.type === "input_image" || b.type === "input_file",
  );
  if (serverHasFiles) return serverContent;
  const pendingFiles = pendingContent.filter(
    (b) => b.type === "input_image" || b.type === "input_file",
  );
  return [...pendingFiles, ...serverContent];
}

/**
 * A committed user-message block carrying the server item id.
 *
 * @param itemId - Server-assigned conversation item id (for dedup + nav).
 * @param content - The committed message content.
 * @param stableKey - The optimistic bubble's temp id when this block is
 *   promoted from one, so the rendered bubble keeps the same React key
 *   across the swap (no remount/flink). Omit for foreign/TUI messages
 *   that had no optimistic predecessor — they mount fresh.
 */
function committedUserBlock(
  itemId: string,
  content: MessageContentBlock[],
  stableKey?: string,
  createdBy?: string,
  createdAtS?: number,
  origin?: string,
): UserMessageBlock {
  return {
    type: "user_message",
    ctx: {
      agent: null,
      depth: 0,
      turn: 0,
      timestamp: 0,
      responseId: "",
      itemId,
      // Live human-author attribution (multi-user); omit when absent so
      // null carries no author. Mirrors itemsToBlocks on cold load.
      ...(createdBy !== undefined ? { createdBy } : {}),
      // Client clock — see blockStream.ctx; keeps server-stamped
      // `createdAtS` comparisons single-clock. A promoted optimistic
      // bubble keeps its send-time stamp rather than re-stamping now.
      ...(createdAtS !== undefined ? { clientCreatedAtS: createdAtS } : {}),
    },
    content,
    stableKey,
    ...(origin !== undefined ? { origin } : {}),
  };
}

/**
 * A superseded session runs no loop, and the one that continues it starts without
 * one, so stop the source session's loop now and say so. Best-effort.
 */
function reportLoopStoppedBySupersession(sessionId: string): void {
  if (getCachedServerInfo()?.session_loops !== true) return;
  // Queued behind a /loop this tab is still arming in that session.
  runSessionTimerMutation(sessionId, () => stopSupersededSessionLoop(sessionId))
    .then((hadLoop) => {
      if (!hadLoop) return;
      toast.info(
        "The loop stopped when this chat moved to a new session. Run /loop again to restart it.",
        { id: `loop-stopped-${sessionId}` },
      );
    })
    .catch(() => {
      // Cleanup failure must not block the redirect.
    });
}

/** The `origin` a consumed user message carries, e.g. `"loop"` for a /loop run. */
function consumedMessageOrigin(event: SessionInputConsumedEvent): string | undefined {
  const origin = event.data.origin;
  return typeof origin === "string" ? origin : undefined;
}

interface RefetchRunnerBackedSessionStateOptions {
  /** Force the AP server to re-read runner-backed caches before returning. */
  refreshState?: boolean;
  /** Apply the broader binding metadata patch in addition to capabilities. */
  applyBindingPatch?: boolean;
  /** The server has signalled that its model-options cache is populated. */
  modelOptionsResolved?: boolean;
}

/**
 * Refetch runner-backed session state and apply it to the store.
 *
 * Native model options are runner-owned. When a session
 * binds before those background fetches land, the snapshot carries empty
 * lists. The server later sends a bare nudge; refetching the snapshot is
 * how the store pulls the cache-warmed fields without clobbering live chat
 * state. Runner-online refreshes can also ask the server to pierce stale
 * caches and then re-apply binding metadata that is safe to update out of
 * band (agent labels, harness, terminal-pending, sandbox state).
 *
 * Best-effort and race-guarded: a failed fetch (runner dropped again
 * mid-flight) leaves existing state in place, and a result for a
 * conversation the user has since switched away from is dropped.
 *
 * :param conversationId: The session to refetch, e.g. ``"conv_abc123"``.
 * :param options: Whether to force a runner-backed refresh and apply the
 *     broader binding patch.
 */
async function refetchRunnerBackedSessionState(
  conversationId: string,
  options: RefetchRunnerBackedSessionStateOptions = {},
): Promise<void> {
  // Liveness, not foreground: `session_model_options` events are
  // one-shot nudges with no replay, and a live background conversation is never
  // re-bound on return — dropping the nudge here would leave its
  // model catalog empty for as long as the entry stays live.
  if (isConversationDisposed(conversationId)) return;
  const launchBeforeFetch = mcpStartupBeforeSnapshot(
    conversationId,
    setterForState(conversationId),
  );
  let session: Session;
  try {
    if (queryClient !== null) {
      session = await queryClient.fetchQuery({
        queryKey: ["session", conversationId],
        queryFn: () => getSessionSlim(conversationId, { refreshState: options.refreshState }),
        staleTime: 0,
        retry: false,
      });
    } else {
      session = await getSessionSlim(conversationId, { refreshState: options.refreshState });
    }
    if (options.modelOptionsResolved === true && (session.codexModelOptions ?? []).length === 0) {
      // The event can race the bind snapshot's in-flight query. Once that
      // request settles, issue a second read instead of accepting its stale [].
      session = await getSessionSlim(conversationId);
      queryClient?.setQueryData(["session", conversationId], session);
    }
  } catch {
    // The runner may have dropped again before the fetch landed. Keep
    // the existing state rather than wiping it on a transient error.
    return;
  }
  // The conversation may have been backgrounded (or evicted) while the request
  // was in flight. Runner-backed state is conversation-scoped, so apply it to
  // the conversation it was fetched for rather than dropping it — a background
  // session's model catalog must be there when the user
  // returns. `setterForState` / `setterFor` no-op once it has been evicted.
  const currentState = setterForState(conversationId);
  if (currentState === null) return;
  if (options.modelOptionsResolved === true && (session.codexModelOptions ?? []).length > 0) {
    racedNativeModelOptions.set(conversationId, session.codexModelOptions ?? []);
  }
  // A delayed catalog only hydrates this session's runner-backed state.
  const statePatch: Partial<ConversationState> =
    options.applyBindingPatch === true
      ? sessionBindingPatch(session, currentState, launchBeforeFetch)
      : { codexModelOptions: session.codexModelOptions ?? [] };
  setterFor(conversationId)(statePatch);
}

/**
 * Normalized plain text of a user message's content blocks.
 *
 * Joins the text blocks (input_text / output_text) and collapses
 * whitespace so a transcript round-trip that reflows spacing still
 * matches the originally-POSTed text. Returns "" when the content
 * carries no text (e.g. an image-only message); callers treat that as
 * "can't dedupe by text".
 */
function messageContentText(content: MessageContentBlock[]): string {
  return content
    .map((b) => (b.type === "input_text" || b.type === "output_text" ? b.text : ""))
    .join(" ")
    .replace(/\s+/g, " ")
    .trim();
}

/**
 * Match a sent `!cmd` using the server's whitespace normalization.
 * Unsent drafts and empty commands cannot acknowledge a submission.
 *
 * @param bubble - A queued optimistic bubble.
 * @param command - The mirrored command, without its leading `!`.
 */
function isShellCommandBubble(bubble: PendingUserMessage, command: string): boolean {
  const wanted = command.replace(/\s+/g, " ").trim();
  if (bubble.initialDraft || wanted === "") return false;
  const text = messageContentText(bubble.content);
  return text.startsWith("!") && text.slice(1).trimStart() === wanted;
}

/** Settle durable identities on both the live and history paths. */
function settleShellInputs(
  state: ChatState,
  inputs: Pick<TerminalCommandEvent, "itemId" | "submission" | "input">[],
  allowLegacy = false,
): Pick<ChatState, "pendingUserMessages" | "settledShellInputs"> & Partial<ChatState> {
  let { pendingUserMessages, settledShellInputs } = state;
  const consumedIds = new Set<string>();
  for (const input of inputs) {
    const { itemId, submission } = input;
    if (submission?.stableId) {
      consumedIds.add(submission.stableId);
      if (inFlightSends.has(submission.stableId)) inFlightSends.set(submission.stableId, true);
    }
    if (
      submission === undefined &&
      (!allowLegacy || settledShellInputs.some((e) => e.itemId === itemId))
    )
      continue;
    const at = pendingUserMessages.findIndex((p) => {
      if (p.initialDraft) return false;
      if (submission !== undefined) {
        return (
          (Boolean(submission.pendingId) &&
            (p.pendingId === submission.pendingId || p.tempId === submission.pendingId)) ||
          (Boolean(submission.stableId) && p.stableId === submission.stableId)
        );
      }
      return input.input !== null && isShellCommandBubble(p, input.input);
    });
    const popped = pendingUserMessages[at];
    if (popped) pendingUserMessages = pendingUserMessages.filter((_, index) => index !== at);
    const previous = settledShellInputs.find((entry) => entry.itemId === itemId);
    settledShellInputs = [
      ...settledShellInputs.filter((entry) => entry.itemId !== itemId),
      {
        itemId,
        tempId: popped?.tempId ?? previous?.tempId,
        pendingId: submission?.pendingId ?? popped?.pendingId ?? previous?.pendingId,
        stableId: submission?.stableId ?? previous?.stableId,
        // Modern shells never generate legacy skip receipts; text is not an identity.
        contentKey: submission === undefined && popped ? contentKeyOf(popped.content) : undefined,
      },
    ].slice(-MAX_SETTLED_SHELL_INPUTS);
  }
  return {
    pendingUserMessages,
    settledShellInputs,
    ...retractDeliveredSendDraft(state, consumedIds, "consumed"),
  };
}

function recoverShellInputs(state: ChatState, blocks: AnyBlock[]) {
  return settleShellInputs(
    state,
    blocks.flatMap((block) =>
      block.type === "terminal_command" &&
      block.kind === "input" &&
      block.ctx.itemId &&
      block.submission !== undefined
        ? [{ itemId: block.ctx.itemId, input: block.input, submission: block.submission }]
        : [],
    ),
  );
}

/** Bound replay protection to the server's maximum pending queue size. */
const MAX_SETTLED_SHELL_INPUTS = 64;

/**
 * Normalized texts of the committed user-message blocks in `blocks`,
 * dropping empties (image-only messages). The dedup baseline for the
 * the snapshot replay in `bindStream`.
 */
function committedUserTextsOf(blocks: AnyBlock[]): string[] {
  return blocks
    .filter((b): b is UserMessageBlock => b.type === "user_message")
    .map((b) => messageContentText(b.content))
    .filter((text) => text.length > 0);
}

/**
 * Canonical JSON key for message content blocks, for correlating a
 * restored in-flight optimistic bubble with a server `pending_inputs`
 * entry by content equality. The server stores the POSTed blocks
 * verbatim, so an exact structural match means "same message" — keys
 * are sorted so serialization order can't break it. Unlike the
 * text-based dedupe this also correlates image-only messages, whose
 * empty text is otherwise unmatchable.
 */
function contentKeyOf(content: MessageContentBlock[]): string {
  const canonical = (v: unknown): unknown => {
    if (Array.isArray(v)) return v.map(canonical);
    if (v !== null && typeof v === "object") {
      const rec = v as Record<string, unknown>;
      return Object.fromEntries(
        Object.keys(rec)
          .sort()
          .map((k) => [k, canonical(rec[k])]),
      );
    }
    return v;
  };
  return JSON.stringify(canonical(content));
}

/**
 * Apply store side effects for a `session.*` SSE event.
 *
 * Exported for direct unit testing — production code reaches this
 * via the `tapSessionEvents` generator wrapping the parsed SSE
 * stream inside `pumpStreamEvents`. The reducer (`BlockStream`)
 * deliberately ignores these events; session-scoped state lives on
 * the store, not on the reducer's internal state machine.
 *
 * :param event: the parsed stream event.
 * :param streamConversationId: the conversation whose stream delivered this
 *     event — the conversation these writes land on, foreground or background.
 *     See {@link applyToConversation}. Omit only in tests that mean "as if
 *     delivered by the active conversation's stream".
 *
 * No-op for events outside the `session.*` family.
 */
/** A send the server saved: sent with a pending id, or replayed from the snapshot. */
function isSavedSend(p: PendingUserMessage): boolean {
  return p.pendingId !== undefined || p.replayed === true;
}

/**
 * Drops the saved copy of an origin-bearing message whose consumed event names no entry.
 * Matches the oldest saved entry with the same origin and content; human input is never touched.
 */
function withoutSavedEcho(
  pending: PendingUserMessage[],
  origin: string,
  content: MessageContentBlock[],
): PendingUserMessage[] {
  const key = contentKeyOf(content);
  const index = pending.findIndex(
    (p) => isSavedSend(p) && p.origin === origin && contentKeyOf(p.content) === key,
  );
  return index === -1 ? pending : pending.filter((_, i) => i !== index);
}

export function handleSessionEvent(event: StreamEvent, streamConversationId?: string): void {
  // Routing is by DELIVERING STREAM, not by event payload: several events
  // (`session.input.consumed`, `session.interrupted`, `session.resource.created`)
  // carry no conversation id at all, so their contents can't say where they
  // belong. Default to the active conversation so a caller that omits the id
  // keeps today's behaviour.
  const sourceConversationId = streamConversationId ?? useChatStore.getState().conversationId;

  /**
   * Write conversation-scoped state onto the conversation whose stream
   * delivered this event — which may be a BACKGROUND one.
   *
   * Every branch below that touches `ConversationState` must go through this
   * rather than `useChatStore.setState` directly. That setter writes the root
   * store, which is only a projection of the conversation on screen: a
   * background stream's writes would be dropped there (its events would vanish,
   * leaving e.g. an optimistic user bubble that never commits), and an
   * unguarded write would paint its status onto the visible conversation.
   * Routing to the entry does both jobs at once — the registry mirrors the
   * active entry back onto the root, so the visible conversation still updates.
   *
   * No-op when the conversation is no longer live (evicted / released), so
   * a late event can't resurrect state for it.
   */
  const applyToConversation = (
    patch: Partial<ConversationState> | ((s: ChatState) => Partial<ConversationState>),
  ): void => {
    setterFor(sourceConversationId)(patch);
  };

  /**
   * Same as {@link applyToConversation}, for events that name their own target.
   *
   * Most `session.*` events carry a `conversationId`. That payload id is
   * authoritative — a session's stream can carry frames about a DIFFERENT
   * conversation (a sub-agent's, or a rotated-away session's) — so it has to
   * agree with the delivering stream before the write applies.
   */
  const applyToNamedConversation = (
    namedConversationId: string,
    patch: Partial<ConversationState> | ((s: ChatState) => Partial<ConversationState>),
  ): void => {
    if (namedConversationId !== sourceConversationId) return;
    applyToConversation(patch);
  };

  const settleLegacyPiCompact = (): void => {
    if (sourceConversationId === null) return;
    const s = setterForState(sourceConversationId);
    // Older Pi extensions finish compaction without running/idle events.
    // Only settle the synthetic control latch, never a prompt or a real turn.
    if (
      s?.sessionHarness !== "pi-native" ||
      s.status !== "streaming" ||
      s.sendLatchedAt === null ||
      s.sessionStatus === "running" ||
      s.activeResponse !== null ||
      s.pendingUserMessages.length > 0
    )
      return;
    applyToConversation({ status: "idle", sendLatchedAt: null });
    useChatStore.getState().flushBackgroundQueues();
  };

  switch (event.type) {
    case "response_completed":
    case "response_failed":
      // Prefer contextTokens (last sub-call total) for the context ring — on
      // tool-call turns, totalTokens is the billing sum across all sub-calls
      // which inflates the ring. contextTokens is set only by multi-sub-call
      // executors (e.g. openai-agents); for all others it is null and we fall
      // back to totalTokens, which equals contextTokens for single-call turns.
      // A FAILED turn carries the usage the harness observed before dying
      // (e.g. the prompt size from an aborted model call): apply it the same
      // way, so the ring reflects real window fill instead of freezing at the
      // previous successful turn's value. Executors that report nothing on
      // failure leave usage null, which no-ops here.
      if (event.response.usage != null) {
        const ringTokens = event.response.usage.contextTokens ?? event.response.usage.totalTokens;
        if (ringTokens != null) {
          applyToConversation({ tokensUsed: ringTokens });
        }
      }
      return;
    case "session_todos":
      // Replace the todo list entirely — each event carries the full
      // current list, not a diff.
      applyToConversation({ todos: event.todos });
      return;
    case "session_terminal_pending":
      // Toggle the Terminal-pill spinner. The runner sets pending=true
      // before auto-creating the terminal and clears it once the
      // terminal lands or auto-create fails.
      applyToConversation((s) => ({
        terminalPending: event.pending,
        mcpStartupLaunch: updateMcpStartupLaunch(s.mcpStartupLaunch, event.pending),
      }));
      return;
    case "session_sandbox_status": {
      const launchEntry =
        sourceConversationId === null ? undefined : conversationRegistry.peek(sourceConversationId);
      if (launchEntry !== undefined) {
        launchStatusRevisions.set(launchEntry, launchStatusRevision(launchEntry) + 1);
      }
      // `ready` clears the launch indicator and starts the launch grace (the runner is
      // up, its terminal not yet); `failed` keeps the reason so the page can explain
      // why the sandbox never came up.
      applyToConversation((s) =>
        event.stage === "ready"
          ? { sandboxStatus: null, sandboxActionDismissed: null, runnerLaunchedAt: Date.now() }
          : {
              sandboxStatus: {
                stage: event.stage,
                error: event.error,
                provider: event.provider,
                details: event.details,
              },
              // A dismissal lasts while the launch keeps asking; any other stage ends it.
              sandboxActionDismissed:
                event.stage === "action_required" ? s.sandboxActionDismissed : null,
            },
      );
      if (event.stage === "failed") void refreshFailedInputs(event.conversationId);
      // The sandbox host is bound before its runner starts; refetch the binding and a
      // host list cached before that host registered, so the composer can name it.
      if (event.stage === "connecting" || event.stage === "ready") {
        void queryClient?.invalidateQueries({
          queryKey: ["session", event.conversationId],
          exact: true,
        });
        void queryClient?.invalidateQueries({ queryKey: ["hosts"] });
        // Cancel pre-binding requests too: invalidation alone reuses an initial fetch.
        void queryClient?.cancelQueries({
          queryKey: ["session-agent", event.conversationId],
          exact: true,
        });
        void queryClient?.invalidateQueries({
          queryKey: ["session-agent", event.conversationId],
          exact: true,
        });
        // The host binding is now durable. Learning it readdresses a stream
        // opened before provisioning, without depending on a browser send.
        void getSessionSlim(event.conversationId)
          .then((session) => {
            queryClient?.setQueryData(["session", event.conversationId], session);
            applyToConversation({ sessionHostId: session.hostId ?? null });
          })
          .catch(() => {});
      }
      // The runner is connected only once the launch is ready.
      if (event.stage === "ready") refetchWorkspaceAfterLaunch(event.conversationId);
      return;
    }
    case "session_mcp_startup": {
      // Mirror the harness's per-MCP-server startup map while the round
      // is in flight; cleared once no server is still `starting`.
      // Failures/cancellations are setup diagnostics (host logs), not
      // conversation content — retaining them rendered an inline notice
      // in the chat viewport and pinned the message-flow branch open.
      applyToConversation((s) => ({
        mcpStartup: activeMcpStartup(event.servers, s.mcpStartupLaunch.dismissed),
      }));
      return;
    }
    case "session_usage": {
      // Apply only fields that arrived; a window-only broadcast must
      // not clobber tokensUsed (and vice versa), and a cost-only
      // broadcast (relay path) carries neither token field. The
      // per-bucket breakdown fields follow the same merge rule.
      const patch: {
        tokensUsed?: number;
        contextWindow?: number;
        sessionCostUsd?: number | null;
        sessionUsageByModel?: Record<string, ModelUsage>;
      } = {};
      if (event.contextTokens !== undefined) {
        patch.tokensUsed = event.contextTokens;
      }
      if (event.contextWindow !== undefined) {
        patch.contextWindow = event.contextWindow;
      }
      if (event.costHidden) {
        patch.sessionCostUsd = null;
      } else if (event.totalCostUsd !== undefined) {
        patch.sessionCostUsd = event.totalCostUsd;
      }
      if (event.usageByModel !== undefined) {
        patch.sessionUsageByModel = event.usageByModel;
      }
      const costChanged = event.totalCostUsd !== undefined || event.costHidden === true;
      const modelsChanged = event.usageByModel !== undefined || event.costHidden === true;
      if (costChanged || modelsChanged) {
        const entry =
          sourceConversationId === null
            ? undefined
            : conversationRegistry.peek(sourceConversationId);
        if (entry !== undefined && !entry.disposed) {
          // A same-value receipt is still newer than an in-flight usage read.
          const revisions = sessionUsageRevisions.get(entry);
          sessionUsageRevisions.set(entry, {
            cost: (revisions?.cost ?? 0) + (costChanged ? 1 : 0),
            models: (revisions?.models ?? 0) + (modelsChanged ? 1 : 0),
          });
        }
      }
      if (event.costHidden) {
        if (queryClient !== null) invalidateAgentCosts(queryClient, true);
        applyToConversation((s) => ({
          ...patch,
          sessionUsageByModel: withoutModelCosts(event.usageByModel ?? s.sessionUsageByModel),
        }));
      } else if (Object.keys(patch).length > 0) {
        applyToConversation(patch);
      }
      return;
    }
    case "session_model":
      // The harness's model report — the launch's own model, or a switch
      // made inside the pane. The value is VERBATIM (the harness's own
      // spelling); it lands on `llmModel`, the reported-model slot every
      // display surface renders from. The request (`sessionModelOverride`)
      // remains deliberately untouched: reports and requests are separate
      // roles. The report also settles any
      // pending switch: whatever the harness says it runs now IS the
      // outcome of the ask.
      applyToNamedConversation(event.conversationId, {
        llmModel: event.model,
        sessionModelSeeded: false,
        pendingModelChange: null,
      });
      return;
    case "error":
      if (event.error.code === "pi_compact_unavailable") settleLegacyPiCompact();
      // A `model_change_not_applied` error is the loud outcome of a model
      // ask the pane never took: settle the pending indicator (the chip
      // already shows the true model). The error block itself renders
      // through the BlockStream reducer as usual.
      if (event.error.code === "model_change_not_applied") {
        applyToConversation((s) =>
          s.pendingModelChange !== null ? { pendingModelChange: null } : {},
        );
      }
      return;
    case "session_title":
      // A `/rename` typed inside a native terminal. The server already
      // persisted `title`, so a reload restores it; patch the caches the
      // sidebar and session snapshot render from so the new name shows
      // without waiting for the next list reconcile. Writes are keyed by
      // the event's own conversation id, so no open-session guard is
      // needed (this stream only carries the open session anyway).
      // Sessions renamed while NOT open converge via the
      // `WS /v1/sessions/updates` diff instead.
      if (queryClient !== null) {
        overlayTitleIntoCaches(queryClient, event.conversationId, event.title);
      }
      return;
    case "session_reasoning_effort":
      // A thinking-level switch made inside a native terminal. The session's own
      // effective effort always lands, background included — a live conversation
      // is never re-bound on return, so dropping it here would leave the picker
      // wrong until a refresh.
      applyToNamedConversation(event.conversationId, {
        sessionReasoningEffort: event.reasoningEffort,
      });
      return;
    case "session_permission_mode":
      // Pane-driven (in-TUI shift+tab) or UI-driven; either way the server
      // has confirmed this is the session's live mode.
      applyToNamedConversation(event.conversationId, {
        claudePermissionMode: event.permissionMode,
      });
      return;
    case "session_collaboration_mode":
      // A Codex /plan switch made in either the web UI or native TUI.
      // Guard by conversation id so a late frame from an aborted stream
      // cannot paint Plan mode onto the newly-opened conversation.
      applyToNamedConversation(event.conversationId, { codexPlanMode: event.mode === "plan" });
      return;
    case "session_background_tasks":
      // Tasks that changed between turns (codex-native background terminals).
      // The count is authoritative, as on a `session.status` edge.
      applyToNamedConversation(event.conversationId, {
        backgroundTaskCount: event.backgroundTaskCount,
        backgroundTasks: event.backgroundTasks,
      });
      return;
    case "session_codex_approval_mode":
      // A Codex approval switch made in the web picker or the native TUI's
      // /permissions popup; the server has confirmed it's the live mode.
      applyToNamedConversation(event.conversationId, {
        codexApprovalMode: event.approvalMode,
      });
      return;
    case "session_presence":
      // Full-state replacement — every presence event carries the
      // complete viewer list, so there is no join/leave ordering to
      // get wrong. Guarded by conversation id so a late frame from a
      // switched-away stream can't paint another session's viewers.
      applyToNamedConversation(event.conversationId, { viewers: event.viewers });
      return;
    case "session_agent_changed":
      // The session's bound agent changed. Apply the binding the event itself carries immediately,
      // then re-derive the label-dependent state (most importantly
      // isNativeTerminalSession, which gates the optimistic-bubble
      // lifecycle) from a fresh snapshot — the event is the only signal
      // an in-place switch produces; the URL doesn't change, so the
      // switchTo/bindStream path never re-runs.
      applyToNamedConversation(event.conversationId, {
        boundAgentId: event.agentId,
        boundAgentName: event.agentName,
      });
      void refreshSessionBinding(event.conversationId);
      // Refresh the header's agent card and the sidebar row for every
      // connected client (the switching client's dialog already does
      // this for itself; observers only learn about it here).
      queryClient?.invalidateQueries({ queryKey: ["session-agent", event.conversationId] });
      queryClient?.invalidateQueries({ queryKey: ["conversations"] });
      // The new agent may sit on the other side of an os_env boundary,
      // flipping Files-tab availability. Mark the environment stale WITHOUT
      // refetching: the server's post-switch runner reset hasn't run yet at
      // this point, so an immediate refetch would re-serve the OLD agent's
      // cached env. The reset publishes session.changed_files.invalidated
      // when done (the prompt refetch); this stale-mark is recovery for a
      // lost reset — the next focus/remount refetch corrects the tab.
      queryClient?.invalidateQueries({
        queryKey: ["workspace-environment", event.conversationId],
        refetchType: "none",
      });
      // The switch closes the old agent's terminals on the runner
      // (reset-state). The runner announces each close with a
      // `session.resource.deleted`, but the terminals cache is
      // SSE-primary with union-on-fetch semantics, so a missed event
      // would leave a dead terminal pinned forever. Reset the cache and
      // refetch from the authoritative endpoint; the new agent's
      // terminal still lands via its own `created` event (the queryFn
      // union keeps any entry that races the fetch).
      queryClient?.setQueryData<TerminalInfo[]>(terminalsQueryKey(event.conversationId), []);
      queryClient?.invalidateQueries({ queryKey: terminalsQueryKey(event.conversationId) });
      return;
    case "compaction_completed":
      settleLegacyPiCompact();
      // Update the context-ring immediately with the post-compaction token
      // estimate so the ring reflects the reduced context without waiting
      // for the next LLM response.completed event.
      if (event.totalTokens != null) {
        applyToConversation({ tokensUsed: event.totalTokens });
      }
      return;
    case "compaction_failed":
      settleLegacyPiCompact();
      // Compaction failed — history is unchanged. Remove every
      // compaction_loading block so the "Compacting…" shimmer disappears
      // without leaving a marker: a long compaction re-announces progress,
      // so more than one loading block may be present.
      applyToConversation((s) => {
        const blocks = s.blocks.filter((b) => b.type !== "compaction_loading");
        return blocks.length === s.blocks.length ? {} : { blocks };
      });
      return;
    case "policy_denied":
      // Policy denied the user input — drop the optimistic bubble (the
      // server won't emit session.input.consumed for denied inputs, so
      // it would otherwise linger in the transcript). The "Working…"
      // indicator is driven by session.status, not this.
      applyToConversation({
        pendingUserMessages: [],
      });
      return;
    case "ui_open_file":
      emitUiOpenFile(event, sourceConversationId);
      return;
    case "browser_action_request":
      // Embedded-browser action: fan out to the relay hook (which claims,
      // executes, posts the result). No store state; no-op without a relay.
      // Carry the delivering conversation so the relay claims/dispatches against
      // the session that issued the action — a background conversation can emit
      // one while a different conversation is on screen, and claiming at the
      // visible session would be rejected as an owner mismatch.
      emitBrowserActionRequest(event, sourceConversationId);
      return;
    case "session_status": {
      // Captured BEFORE the patch below adopts event.responseId, so a
      // running/waiting status carrying an unseen id marks a new turn.
      const prevResponseId = useChatStore.getState().activeResponse?.responseId;
      // A stop waiting on this session's turn ends with it, or once a later turn runs.
      const pendingStop = pendingInterrupts.get(event.conversationId);
      if (pendingStop !== undefined && event.status === "waiting") pendingStop.parked = true;
      // Back from `waiting` without naming the stop's turn, it may be a later one.
      const resumesUnconfirmed =
        event.status === "running" &&
        pendingStop?.parked === true &&
        !(event.responseId && event.responseId === pendingStop.responseId);
      if (resumesUnconfirmed && event.conversationId === sourceConversationId) {
        toast.info(UNCONFIRMED_STOP_NOTICE);
      }
      const stopEnds =
        endsTurn(event.status) ||
        resumesUnconfirmed ||
        (event.status === "running" &&
          supersedesPendingStop(event.conversationId, event.responseId));
      if (
        event.status === "running" &&
        !stopEnds &&
        event.conversationId === sourceConversationId
      ) {
        adoptPendingStopTurn(event.conversationId, event.responseId);
      }
      // The status patch is conversation-scoped; the cache/query side effects
      // further down are deliberately NOT (they are keyed by explicit id, so a
      // sub-agent's status still refreshes its parent's rail).
      applyToNamedConversation(event.conversationId, (s) => {
        // `sessionStatus` tracks the server's session-level status 1:1 — a
        // server `idle` means the session is idle, full stop, and the
        // "Working…" indicator (which reads only `sessionStatus`) turns off.
        // There is exactly one idle heuristic and it lives server-side (the
        // runner's PTY-activity watcher); the client must not second-guess it.
        // The bubble lifecycle below (`status`/`activeResponse`) still defers
        // to response_end, but that is separate from the session-level status.
        const patch: Partial<ChatState> = {
          sessionStatus: event.status,
          // Not sticky, unlike the background tally: every edge carries the
          // current reason (the runner re-attaches it to its own pane edges),
          // so an absent one means "no longer parked".
          blockedOn: event.blockedOn ?? null,
          streamShowsRunning: event.status === "running",
        };
        if (event.status === "running") patch.sendLatchSeenRunning = s.sendLatchedAt;
        // A turn that ended on its own leaves no stop to wait for.
        if (stopEnds) patch.stopRequested = false;
        // The background-shell tally is STICKY. Only the Stop-hook-derived
        // status carries an authoritative count (the forwarder relabels its
        // `idle` to `waiting` and attaches `background_task_count`); the
        // PTY-activity watcher's running/idle edges carry none (`undefined`).
        // A claude-native turn that ends with shells still running emits, in
        // order: the Stop hook's `waiting`(+count), then — ~1s later, once the
        // pane quiesces — a bare PTY-activity `idle` (no count). If that
        // trailing `idle` reset the count the spinner would vanish a beat
        // after it appeared. So: an explicit count is authoritative (a Stop
        // hook's `0` clears it, so a finished shell drops the indicator on the
        // next turn end; a positive count sets it); `undefined` leaves it
        // untouched. A new `running` turn does NOT clear it — background shells
        // outlive turn boundaries, so the pill stays lit alongside the "Working…"
        // shimmer and the next Stop hook re-reports authoritatively. Only a
        // failure clears it (a dead session may never post another count to drop
        // a stale tally). Mirrors the server's `_publish_status`.
        if (event.backgroundTaskCount !== undefined) {
          patch.backgroundTaskCount = event.backgroundTaskCount;
          // Detail rides with the authoritative count on the same edge, so it
          // is authoritative too: a Stop hook that names its shells sets the
          // list; an older runner that sent count-only clears it to []. Keeps
          // the detail in lockstep with the number the pill shows.
          patch.backgroundTasks = event.backgroundTasks ?? [];
        } else if (event.status === "failed") {
          patch.backgroundTaskCount = 0;
          patch.backgroundTasks = [];
        }
        // Only a claude-native `waiting` edge names background agents; any other
        // edge ends that wait (the agent finished or a new turn started).
        patch.backgroundAgents =
          event.status === "waiting" ? (event.backgroundAgents ?? []) : EMPTY_BACKGROUND_AGENTS;
        if (event.status === "failed" && s.blocks.some(isLiveProvisionalBlock)) {
          patch.blocks = s.blocks.map((block) =>
            isLiveProvisionalBlock(block) && block.type === "text_done" && block.previewInterrupted
              ? { ...block, previewInterrupted: false }
              : block,
          );
        }
        if (event.responseId !== undefined && event.status === "running") {
          patch.status = "streaming";
          patch.activeResponse = {
            responseId: event.responseId,
            state: "streaming",
            error: null,
          };
          // Blocks the reducer emitted before this edge named the turn
          // (codex opens reasoning ~2s earlier) carry no response id, so
          // they'd group into their own bubble beside the turn's own.
          // Attribute them to the turn they belong to. The turn also takes
          // over any "Compacting…" spinner still on screen.
          const attributed =
            adoptTrailingUnattributedBlocks(s.blocks, event.responseId) ?? s.blocks;
          const adopted = adoptCompactionSpinners(attributed, event.responseId) ?? attributed;
          if (adopted !== s.blocks) patch.blocks = adopted;
        }
        // The open turn this edge settles, whose spinner goes with it.
        let settledResponseId: string | null = null;
        // `waiting` is a TURN-END edge (the turn already finished; only
        // background work — background shells / sub-agents — outlives it). It
        // must finalize the local send lifecycle exactly like `idle`, NOT keep
        // it "streaming": the composer's send gate and "(queued)" placeholder
        // key off local `status`, so leaving it streaming would queue every new
        // message until the background work ends. The claude/cursor-native Stop
        // hook posts `waiting` WITH the ended turn's `response_id`, so it lands
        // here rather than via a bare PTY `idle`. `sessionStatus` stays
        // `waiting` (set above) and `backgroundTaskCount` is untouched, so the
        // "Working…" spinner and sidebar dot keep reflecting the background work.
        if (event.status === "idle" || event.status === "failed" || event.status === "waiting") {
          if (event.responseId !== undefined && s.activeResponse?.responseId === event.responseId) {
            patch.status = "idle";
            if (s.activeResponse.state === "streaming") settledResponseId = event.responseId;
            if (s.activeResponse.state !== "cancelled") {
              patch.activeResponse = {
                responseId: event.responseId,
                state: event.status === "failed" ? "failed" : "completed",
                error: null,
                completedAt: Date.now(),
              };
            }
          } else {
            // Terminal edge without a matching response id. This is the
            // NORMAL turn-end shape for most emitters — the status file's
            // bare `idle` and orchestration teardown carry none — so a
            // still-streaming turn is finalized here rather than left
            // "streaming" forever (which hid the settled turn's "Worked for"
            // fold and Fork action until a reload re-derived lifecycle from
            // the snapshot). Every terminal edge that reaches this point is
            // now a real turn end: control signals (policy deny, compaction)
            // no longer publish status. A `cancelled` turn is preserved as-is.
            patch.status = "idle";
            if (s.activeResponse?.state === "streaming") {
              settledResponseId = s.activeResponse.responseId;
              patch.activeResponse = {
                ...s.activeResponse,
                state: event.status === "failed" ? "failed" : "completed",
                error: null,
                completedAt: Date.now(),
              };
            }
          }
          // Clear ALL pending user messages on terminal status. Any
          // message still pending when the session reaches idle was
          // either consumed (input.consumed event raced ahead) or
          // denied by policy (no input.consumed fires). In both
          // cases, keeping it in pendingUserMessages would leave a
          // dangling optimistic bubble in the transcript. (The
          // "Working…" indicator no longer reads this — it tracks
          // session.status directly — but the bubble cleanup still
          // matters.)
          //
          // EXCEPT native-terminal sessions (claude/codex-native): their
          // web message isn't persisted at POST time — it round-trips
          // through the vendor TUI and is reconciled by the transcript
          // forwarder's session.input.consumed event, which can arrive
          // AFTER a transient idle/failed (Claude cold-start on resume,
          // runner-relaunch status churn). Clearing here would drop the
          // optimistic bubble before its consumed event lands, leaving a
          // multi-second gap until the committed item re-renders. Native
          // pending bubbles are reconciled by that consumed event (+ the
          // server-side pending_inputs TTL), and native denials roll back
          // via the POST `denied` response — so the idle-clear is never
          // needed for them and only races the round-trip.
          //
          // A held first message (`initialDraft`) is not sent yet, so no turn
          // edge settles it; only Stop takes it back.
          // A send the server saved (sent with a pending id, or replayed from a reload) stays
          // until its consumed event or a failed-input receipt settles it, past a turn end.
          const keepsBubble = (p: PendingUserMessage) =>
            p.initialDraft ||
            (isSavedSend(p) &&
              !s.failedInputs.some((input) => input.pendingId === (p.pendingId ?? p.tempId)));
          const survivors = s.isNativeTerminalSession
            ? s.pendingUserMessages
            : s.pendingUserMessages.filter(keepsBubble);
          if (survivors.length !== s.pendingUserMessages.length || survivors.some((p) => p.posted))
            patch.pendingUserMessages = survivors.map((p) =>
              p.posted === true ? { ...p, outlivedTurn: true } : p,
            );
        }
        // Surface terminal-native failures carried only by session status.
        // Deduplicate repeated status edges for one response, but preserve the
        // same failure on later turns so each rejected prompt has a visible error.
        const statusError = event.error;
        const statusResponseId = event.responseId ?? s.activeResponse?.responseId ?? "";
        const hasMatchingStatusError =
          statusError != null &&
          s.blocks.some(
            (block) =>
              block.type === "error" &&
              block.ctx.responseId === statusResponseId &&
              block.code === statusError.code &&
              block.message === statusError.message,
          );
        if (event.status === "failed" && statusError != null && !hasMatchingStatusError) {
          const responseAgents = new Set(
            s.blocks.flatMap((block) =>
              event.responseId &&
              block.ctx.responseId === event.responseId &&
              (block.type === "response_start" ||
                block.type === "text_done" ||
                block.type === "tool_group" ||
                block.type === "reasoning_block") &&
              block.ctx.agent?.trim()
                ? [block.ctx.agent.trim()]
                : [],
            ),
          );
          const statusAgentName =
            responseAgents.size === 1 ? responseAgents.values().next().value : undefined;
          patch.blocks = [
            ...s.blocks,
            {
              type: "error",
              ctx: {
                agent: null,
                depth: 0,
                turn: 0,
                timestamp: 0,
                responseId: statusResponseId,
                itemId: null,
              },
              message: statusError.message,
              source: "",
              code: statusError.code,
              ...structuredErrorFields(statusError, statusAgentName),
              fromSessionStatus: true,
            } satisfies ErrorBlock,
          ];
        }
        if (settledResponseId !== null) {
          const settled = withoutSettledCompactionSpinners(
            patch.blocks ?? s.blocks,
            settledResponseId,
          );
          if (settled !== null) patch.blocks = settled;
        }
        // A live runner makes its disconnect card stale. Automatic resume
        // failure supersedes it too, including its manual resume action.
        if (event.status !== "failed" || statusError?.code === "session_recovery_failed") {
          const current = patch.blocks ?? s.blocks;
          const reachable = current.filter(
            (b) => !(b.type === "error" && b.code === "runner_disconnected"),
          );
          if (reachable.length !== current.length) patch.blocks = reachable;
        }
        return patch;
      });
      // The turn ended: a stop still waiting for it would only reach the next one.
      if (stopEnds && event.conversationId === sourceConversationId) {
        cancelPendingInterrupt(event.conversationId);
      }
      // Refetch the snapshot at turn START too: the runner persists
      // turn-scoped labels (e.g. the cost advisor's `cost_control.plan`
      // verdict) before the harness runs, so the verdict can render
      // mid-turn instead of waiting for the idle/failed refetch below.
      // Once per turn: later running/waiting ticks repeat the responseId
      // the patch above adopted. `exact` spares the heavier
      // ["session", id, "items", ...] queries a mid-turn refetch.
      if (
        event.responseId !== undefined &&
        event.responseId !== prevResponseId &&
        (event.status === "running" || event.status === "waiting")
      ) {
        queryClient?.invalidateQueries({
          queryKey: ["session", event.conversationId],
          exact: true,
        });
      }
      // Patch the active session's row in the sidebar list cache so its
      // status badge flips in lockstep with this live SSE event, instead
      // of lagging up to one 4 s `useConversations` poll behind the
      // chat's "Working…" indicator — the exact desync users hit on a
      // claude-native session (chat clears/sets working instantly while
      // the sidebar dot stays stale).
      patchConversationStatusInCache(event.conversationId, event.status);
      // On turn completion, refresh the Agents-rail preview for this
      // conversation. A child (added agent) finishing a turn leaves a stale
      // last_message_preview in its parent's child-sessions list (the runner
      // can't read a claude-native reply from its in-process history), and the
      // root's own snapshot — which feeds the rail's "main" preview — goes
      // stale the same way. Invalidate the matching query so the fresh,
      // server-computed preview lands without a manual navigate-away.
      if (event.status === "idle" || event.status === "failed") {
        const snapshot = queryClient?.getQueryData<Session>(["session", event.conversationId]);
        if (snapshot?.parentSessionId) {
          // A child finished: refetch its parent's child list for the row's
          // fresh, server-computed preview.
          queryClient?.invalidateQueries({
            queryKey: childSessionsQueryKey(snapshot.parentSessionId),
          });
        } else {
          // Root (or cold-cache) session: its own snapshot carries the
          // rail's "main" preview text.
          queryClient?.invalidateQueries({
            queryKey: ["session", event.conversationId],
          });
        }
      }
      // Draining the queue is level-triggered (a React effect calls
      // maybeFlushQueuedHead on every status/queue change), NOT edge-triggered
      // here — a single "flush on the idle event" is fragile: a message queued
      // just after the idle edge, or an SSE reconnect that replays state
      // without a fresh transition, would strand the queue forever.
      return;
    }
    case "session_input_consumed": {
      applyToConversation({ startupPending: false });
      // A native Stop's receipt places its message in the transcript.
      if (sourceConversationId && event.clearedPendingId) {
        notePlanStopReceipt(sourceConversationId, event.clearedPendingId, event.itemId);
      }
      // A retry from another client may have delivered an undelivered message: clear
      // it now when the receipt names it (native ones do), and re-read either way,
      // superseding any failure read still in flight from before the delivery.
      if (
        sourceConversationId &&
        ((setterForState(sourceConversationId)?.failedInputs.length ?? 0) > 0 ||
          startupReads.has(sourceConversationId))
      ) {
        const deliveredId = event.clearedPendingId;
        if (deliveredId) {
          applyToConversation((s) => ({
            failedInputs: s.failedInputs.filter((input) => input.pendingId !== deliveredId),
          }));
        }
        void refreshFailedInputs(sourceConversationId);
      }
      // This committed item may be a send whose POST failed client-side —
      // its arrival proves that send was delivered, so retract the draft
      // before it (re)populates the composer with an already-sent prompt,
      // and drop the send's failure card.
      if (inFlightSends.has(event.itemId)) inFlightSends.set(event.itemId, true);
      for (const listener of deliveredSendListeners) {
        listener(event.itemId);
        if (event.clearedPendingId) listener(event.clearedPendingId);
      }
      applyToConversation((s) => {
        const committedIds = new Set([event.itemId]);
        // A late copy of an item already shown is not a new message.
        const content = hasCommittedItem(s.blocks, event.itemId)
          ? null
          : userContentFromEvent(event);
        const blocks = withoutDeliveredSendFailureCards(
          s.blocks,
          committedIds,
          content === null ? [] : [messageContentText(content)],
        );
        return {
          ...retractDeliveredSendDraft(s, committedIds, "consumed"),
          ...(blocks === s.blocks ? {} : { blocks }),
        };
      });
      // Hidden meta inputs stay hidden — except a background-task wake,
      // which `userContentFromEvent` re-labels as a system marker.
      if (event.isMeta === true && userContentFromEvent(event) === null) return;
      if (
        !isHumanAuthoredInput(event) &&
        isClaudeAgentMessageContent(userContentFromEvent(event) ?? [])
      ) {
        return;
      }
      // Promote the matching optimistic bubble into committed history.
      // Three ways to find it, in order of precision:
      //   1. By id — the server tells us which pending-input entry this
      //      message drained (clearedPendingId = the FIFO-oldest entry's
      //      id), so we drop that exact bubble. Covers snapshot-hydrated
      //      bubbles and optimistic ones whose sender adopted the id.
      //   2. FIFO head — for an optimistic bubble whose POST hasn't
      //      returned the id to adopt yet (consumed raced ahead), or a
      //      cross-client send. Per-session SSE ordering makes the head
      //      the right entry. No text match: the native transcript
      //      reformats text (reply-quote `>` blockquotes, `[Attached:]`
      //      markers), so a text guard would wrongly skip the drop and
      //      strand the bubble as a duplicate. Only system markers, which
      //      never had a bubble here, are held back.
      //   3. No pending entry — render the event payload as a fresh
      //      committed bubble (TUI-typed message, marker, or another
      //      client).
      applyToConversation((s) => {
        const eventContent = userContentFromEvent(event);
        const pendingHead = s.pendingUserMessages[0];
        // A message no human typed (a /loop run) was never an optimistic bubble here, so
        // it may only clear the entry the server names, never the FIFO head.
        const origin = consumedMessageOrigin(event);
        const ownsNoBubble = origin !== undefined;
        // Bare envelopes typed in the terminal must not consume unrelated web input.
        const unmatchedEnvelope =
          eventContent !== null &&
          isClaudeAgentMessageContent(eventContent) &&
          (!pendingHead || contentKeyOf(pendingHead.content) !== contentKeyOf(eventContent));
        // An older server's skip receipt names a `!cmd` bubble its shell input already
        // cleared: it owns no bubble, and the FIFO head belongs to a later message.
        const named = event.clearedPendingId;
        const settledShell =
          !!named &&
          s.settledShellInputs.some(
            (entry) =>
              entry.pendingId === named ||
              entry.tempId === named ||
              (!entry.pendingId &&
                eventContent !== null &&
                entry.contentKey === contentKeyOf(eventContent)),
          );
        if (hasCommittedItem(s.blocks, event.itemId)) {
          // The committed copy is already in `blocks` — the forwarder-mirrored
          // item beat this event through the stream, or a snapshot merge
          // inserted it. Still ack the optimistic bubble: returning without
          // dropping it strands a duplicate user bubble at the transcript tail.
          // Same precision order as below (named entry, then FIFO head), minus
          // the append.
          const cleared = event.clearedPendingId;
          const at = cleared
            ? s.pendingUserMessages.findIndex(
                (p) => p.tempId === cleared || p.pendingId === cleared,
              )
            : -1;
          if (at >= 0) {
            return {
              pendingUserMessages: [
                ...s.pendingUserMessages.slice(0, at),
                ...s.pendingUserMessages.slice(at + 1),
              ],
            };
          }
          if (settledShell) return {};
          if (origin !== undefined && eventContent !== null) {
            const pending = withoutSavedEcho(s.pendingUserMessages, origin, eventContent);
            return pending === s.pendingUserMessages ? {} : { pendingUserMessages: pending };
          }
          // FIFO-head fallback — same marker guard as the promote path below. A
          // mirrored system marker (the vendor CLI's own `[Request interrupted
          // by user]` record) is synthesized by the CLI, owns no pending entry,
          // and arrives with clearedPendingId unset; dropping the head would
          // steal a real queued message's bubble. Hold the head back for a marker.
          if (
            ownsNoBubble ||
            unmatchedEnvelope ||
            (eventContent !== null && isSystemUserContent(eventContent))
          ) {
            return {};
          }
          if (s.pendingUserMessages.length === 0 || s.pendingUserMessages[0]?.initialDraft)
            return {};
          return { pendingUserMessages: s.pendingUserMessages.slice(1) };
        }

        // 1. Drop by id when the server names the drained entry.
        const cleared = event.clearedPendingId;
        if (cleared) {
          const idx = s.pendingUserMessages.findIndex(
            (p) => p.tempId === cleared || p.pendingId === cleared,
          );
          if (idx >= 0) {
            const matched = s.pendingUserMessages[idx]!;
            const content = committedContentFor(event, matched.content);
            if (content === null) return {};
            return {
              pendingUserMessages: [
                ...s.pendingUserMessages.slice(0, idx),
                ...s.pendingUserMessages.slice(idx + 1),
              ],
              // stableKey = the optimistic bubble's temp id → the
              // promoted bubble keeps the same React key (no remount).
              blocks: [
                ...s.blocks,
                committedUserBlock(
                  event.itemId,
                  content,
                  matched.tempId,
                  event.createdBy ?? matched.author,
                  matched.createdAtS,
                  origin,
                ),
              ],
            };
          }
        }

        // 2. FIFO head fallback (id not adopted yet / cross-client).
        //    Skipped for an unsent draft or a mirrored system marker (the vendor CLI's own
        //    interrupt record): it is synthesized by the CLI, never queued
        //    here, so popping the head would hand the queued message's
        //    uploads to the marker and leave the real message empty. A
        //    `[System: …]` notice DOES have a pending entry, but the server
        //    drains it and names it via `clearedPendingId`, so it lands on
        //    branch 1 and never reaches this fallback.
        const head =
          settledShell ||
          ownsNoBubble ||
          unmatchedEnvelope ||
          (eventContent !== null && isSystemUserContent(eventContent)) ||
          s.pendingUserMessages[0]?.initialDraft
            ? undefined
            : s.pendingUserMessages[0];
        if (head) {
          const content = committedContentFor(event, head.content);
          if (content === null) return {};
          return {
            pendingUserMessages: s.pendingUserMessages.slice(1),
            // stableKey = the popped optimistic bubble's temp id so the
            // promoted bubble keeps the same React key (no remount/flink).
            blocks: [
              ...s.blocks,
              committedUserBlock(
                event.itemId,
                content,
                head.tempId,
                event.createdBy ?? head.author,
                head.createdAtS,
              ),
            ],
          };
        }

        // 3. Nothing pending (or a marker that owns no bubble) — render the
        //    event payload fresh.
        if (eventContent === null) return {};
        return {
          pendingUserMessages:
            origin !== undefined
              ? withoutSavedEcho(s.pendingUserMessages, origin, eventContent)
              : s.pendingUserMessages,
          blocks: [
            ...s.blocks,
            committedUserBlock(
              event.itemId,
              eventContent,
              undefined,
              event.createdBy,
              undefined,
              origin,
            ),
          ],
        };
      });
      return;
    }
    case "slash_command":
      applyToConversation((s) => {
        const receiptId = `item:${event.itemId}`;
        if (s.settledCommandIds.includes(receiptId)) return {};
        const named = event.clearedPendingId;
        let at =
          named == null
            ? -1
            : s.pendingUserMessages.findIndex((p) => p.tempId === named || p.pendingId === named);
        if (at < 0 && named !== undefined) {
          // Managed first inputs have no id; expired server entries lose theirs.
          // Only a unique, accepted local command may use the text fallback.
          const texts = [event.name, event.name.split(":").at(-1)!].map((name) =>
            `/${name} ${event.arguments}`.replace(/\s+/g, " ").trim(),
          );
          const matches = s.pendingUserMessages.flatMap((p, i) =>
            p.posted &&
            !p.replayed &&
            !p.initialDraft &&
            (named === null || p.pendingId === undefined) &&
            (event.createdBy === undefined || event.createdBy === p.author) &&
            texts.includes(messageContentText(p.content))
              ? [i]
              : [],
          );
          if (matches.length === 1) at = matches[0]!;
        }
        if (named === undefined && !s.pendingUserMessages[0]?.initialDraft) at = 0;
        return {
          pendingUserMessages:
            at < 0 ? s.pendingUserMessages : s.pendingUserMessages.filter((_, i) => i !== at),
          // A named receipt can beat its POST reply; repeated receipts are inert.
          settledCommandIds: [...s.settledCommandIds, receiptId, ...(named ? [named] : [])].slice(
            -MAX_SETTLED_SHELL_INPUTS,
          ),
        };
      });
      return;
    case "terminal_command": {
      if (event.kind !== "input") return;
      applyToConversation((s) => settleShellInputs(s, [event], true));
      return;
    }
    case "session_interrupted":
      // Explicit user-cancel signal. Distinguishes "interrupted by
      // user action" from the generic `response.incomplete` that
      // the responses-API path emits. Sets the active response's
      // state to `cancelled`; the response_end branch of the pump
      // becomes a no-op when it sees the existing terminal state.
      // Stop deletes the saved sends the agent has not taken, with no
      // receipt, so drop their bubbles here (as the Stop tab does).
      applyToConversation((s) => {
        if (s.isNativeTerminalSession || !s.pendingUserMessages.some(isSavedSend)) return {};
        return {
          pendingUserMessages: s.pendingUserMessages.filter(
            (p) => p.initialDraft || !isSavedSend(p),
          ),
        };
      });
      if (event.responseId !== undefined) {
        const interruptedResponseId = event.responseId;
        applyToConversation((s) => {
          if (s.interruptedResponseIds.includes(interruptedResponseId)) return {};
          return {
            interruptedResponseIds: [...s.interruptedResponseIds, interruptedResponseId],
          };
        });
      }
      finalizeCurrentActive("cancelled", event.responseId, sourceConversationId);
      // Stopping the turn stops its compaction, and the idle that follows a
      // native stop may name no turn, so the stop itself retires the spinner.
      applyToConversation((s) => {
        const stopped = s.activeResponse?.responseId;
        const blocks = stopped ? withoutSettledCompactionSpinners(s.blocks, stopped) : null;
        return blocks === null ? {} : { blocks };
      });
      return;
    case "session_created":
      // A side chat the user asked for (via `/side`, the `+` tray, or the rail's
      // "+"): open it as a soft tab in the main chat's Workspace rail — the user
      // stays in the main conversation, the side chat streams beside it. Guarded
      // on `awaitingSideChatFor` so an agent-spawned sub-agent never opens a tab.
      useChatStore.setState((s) => {
        if (!event.childSessionId || s.awaitingSideChatFor !== event.conversationId) return {};
        // Open on the user's explicit side-chat latch: they just asked for a
        // side chat on THIS parent, so the child arriving under it is the one to
        // open. (A concurrent ordinary sub-agent under the same parent could in
        // theory be opened instead — a known, narrow edge; the latch is armed
        // only by an explicit side-chat request, so it is rare in practice.)
        return {
          awaitingSideChatFor: null,
          sideChatToOpen: { childId: event.childSessionId, parentId: event.conversationId },
        };
      });
      // Sub-agent spawn signal. Invalidate the parent's child-sessions
      // query so the execution-log panel re-fetches and renders the
      // new child without waiting for the next poll or manual refresh.
      if (event.conversationId && queryClient) {
        refreshChildSessions(queryClient, event.conversationId);
      }
      return;
    case "session_superseded":
      // The conversation we're viewing was rotated away (e.g. Claude
      // `/clear`): follow it to the new one. Guard on the active
      // conversation id so a late event from a stream we've already
      // switched away from can't yank the user, and ignore a self-target
      // no-op. `ChatPage` observes `redirectToConversationId` and performs
      // the actual react-router navigation.
      // Writes app-global state (`redirectToConversationId`) alongside
      // conversation state, so it keeps its own guard rather than going through
      // `applyToConversation`: the redirect only makes sense for the
      // conversation on screen, and a background conversation that gets
      // superseded should redirect when the user switches to it, not before.
      const viewed = useChatStore.getState().conversationId;
      const movedOn = viewed === event.conversationId && event.targetConversationId !== viewed;
      useChatStore.setState((s) => {
        if (s.conversationId !== event.conversationId) return {};
        if (event.targetConversationId === s.conversationId) return {};
        return { redirectToConversationId: event.targetConversationId };
      });
      // The user is being moved on from this session, so their loop here ends.
      if (movedOn) reportLoopStoppedBySupersession(event.conversationId);
      // The rotation happened mid-input: the `/clear` (or whatever the user just
      // sent) never gets a `session.input.consumed` on THIS conversation — the
      // runner moved to the new one — so its optimistic bubble would otherwise
      // spin forever. Drop it; resuming starts a fresh turn.
      applyToNamedConversation(event.conversationId, { pendingUserMessages: [] });
      return;
    case "session_btw_sidechat":
      // Transient /btw sidechat overlay: show the question + answer in a
      // dismissable panel. Guard on active conversation so late events from
      // switched-away streams don't hijack the UI. Clear pendingUserMessages
      // and activeResponse (mirroring superseded behavior) to reset state.
      applyToNamedConversation(event.conversationId, {
        btwSidechat: {
          question: event.question,
          answer: event.answer,
          truncated: event.truncated,
        },
        pendingUserMessages: [],
        activeResponse: null,
      });
      return;
    case "session_resource_created":
      if (event.resource.type === "terminal") {
        applyTerminalCreated(event.resource as unknown as Record<string, unknown>);
      }
      return;
    case "session_resource_deleted":
      if (event.resourceType === "terminal") {
        applyTerminalDeleted(event.sessionId, event.resourceId);
      }
      return;
    case "session_child_session_updated":
      // Child status delta pushed to the parent stream — patch the
      // child-sessions cache in place (no refetch). Also covers the
      // snapshot-on-connect frames, which reuse this event shape.
      applyChildSessionUpdated(event.conversationId, event.childSessionId, event.child);
      // A claude-native child's turn-complete delta carries busy=false but no
      // last_message_preview (its reply lives in the tmux pane, not the
      // runner's in-process history). Refetch the parent's child list so the
      // server-computed preview lands instead of staying stale.
      if (event.child.busy === false && event.child.last_message_preview === undefined) {
        queryClient?.invalidateQueries({
          queryKey: childSessionsQueryKey(event.conversationId),
        });
      }
      return;
    case "session_journal_appended":
      // A new journal entry for the Tasks tab; the cache drops duplicates by ID.
      if (queryClient) applyJournalEntry(queryClient, event.conversationId, event.entry);
      // The agent's first plan, arriving while its session is on screen, opens the tab.
      if (
        isFirstPlan(event.entry) &&
        event.conversationId === useChatStore.getState().conversationId
      ) {
        showTasksTabBesideChat(event.conversationId);
      }
      return;
    case "session_changed_files_invalidated":
      // Coarse "something changed" signal. Coalesce bursts into one
      // changed-files/root refresh, and mark expanded directory caches
      // stale without immediately refetching every visible folder.
      scheduleWorkspaceFilesystemInvalidation(event.sessionId);
      return;
    case "session_terminal_activity":
      // Runner-determined PTY-output pulse — drives the "active" badge
      // for any terminal without a client attach.
      useTerminalActivityStore.getState().pulse(event.terminalId);
      return;
    case "session_model_options":
      // A runner-owned native model catalog just resolved. Refetch the
      // cache-warmed snapshot so the picker uses the authoritative options.
      void refetchRunnerBackedSessionState(event.conversationId, {
        modelOptionsResolved: true,
      });
      return;
    case "tool_result":
      // Tool results are not a reliable correlation signal for
      // approval cards. In Codex and native harnesses, multiple
      // elicitations can be pending at once while the tool result
      // event carries only a call id, not the elicitation id. The
      // server publishes ``response.elicitation_resolved`` with the
      // exact id when an approval is answered elsewhere; only that
      // event is allowed to flip a pending card to "Resolved
      // elsewhere".
      return;
    case "elicitation_resolved":
      // Without a verdict the card can reopen if the prompt re-parks, so keep its draft.
      if (event.action) clearAskUserQuestionDraft(event.elicitationId);
      // Match by id, not first-pending — the `pending` guard keeps
      // a user-delivered verdict from being overwritten by a later
      // duplicate-resolve.
      applyToConversation((s) => {
        const matchIdx = s.blocks.findIndex(
          (b) =>
            b.type === "elicitation" &&
            b.elicitationId === event.elicitationId &&
            !b.nativeDeliveryResolved &&
            (b.status === "pending" || Boolean(b.nativeDelivery)),
        );
        if (matchIdx === -1) return {};
        const target = s.blocks[matchIdx] as ElicitationBlock;
        const updated: ElicitationBlock = {
          ...target,
          status: "responded",
          ...(target.nativeDelivery
            ? { nativeDeliveryResolved: event.reason !== "unanswered" }
            : {}),
          // Carry the verdict when the event delivers one so an approval
          // answered on another surface reads "Approved"/"Rejected";
          // fall back to the neutral pill only when it is truly unknown.
          // "unanswered" refines that pill: nobody answered before the
          // agent stopped waiting, so the card can say what to do next.
          response: {
            action: event.action ?? "auto_resolved",
            ...(event.reason ? { reason: event.reason } : {}),
          },
        };
        return {
          blocks: [...s.blocks.slice(0, matchIdx), updated, ...s.blocks.slice(matchIdx + 1)],
        };
      });
      return;
  }
}

/**
 * Patch the active session's row in the sidebar conversations cache so
 * its status badge tracks the live ``session.status`` SSE event instead
 * of lagging up to one ``useConversations`` poll (4 s) behind the chat's
 * "Working…" indicator.
 *
 * Mirrors the server's list-status collapse (``GET /v1/sessions`` in
 * ``sessions.py``): ``running``/``waiting`` → ``"running"``, ``failed``
 * → ``"failed"``, ``idle`` → ``"idle"``. The next list poll re-confirms
 * the same value — the server's ``_session_status_cache`` was written by
 * the same event — so this never fights the poller. Only the active
 * session has a bound stream, so only its row updates live; other rows
 * still reconcile on the poll, which is exactly the badge the user
 * compares against the open chat.
 *
 * No-ops (returns the cached reference unchanged) when the row is absent
 * or already shows the target status, so repeated ``running`` ticks
 * don't churn the sidebar.
 */
function patchConversationStatusInCache(
  conversationId: string,
  sessionStatus: SessionStatus,
): void {
  if (queryClient === null) return;
  // Background shells outliving a turn do NOT light the row: the server
  // delivers that turn-end as `idle` (it takes a new message right away), and
  // the in-chat indicator still reports the shells from the tally.
  const working = sessionStatus === "running" || sessionStatus === "waiting";
  const listStatus: NonNullable<Conversation["status"]> =
    sessionStatus === "failed" ? "failed" : working ? "running" : "idle";
  queryClient.setQueriesData<InfiniteData<ConversationsPage>>(
    { queryKey: ["conversations"] },
    (data) => {
      if (!data) return data;
      let mutated = false;
      const pages = data.pages.map((page) => {
        const idx = page.data.findIndex((c) => c.id === conversationId);
        if (idx === -1 || page.data[idx].status === listStatus) return page;
        mutated = true;
        const nextData = [...page.data];
        nextData[idx] = { ...nextData[idx], status: listStatus };
        return { ...page, data: nextData };
      });
      return mutated ? { ...data, pages } : data;
    },
  );
  // The sidebar's fetched row for an open session outside the loaded pages.
  // Writing an unchanged row would still mark it fresh and notify subscribers.
  const backfillKey = ["conversation-backfill", conversationId];
  const backfillRow = queryClient.getQueryData<Conversation | null>(backfillKey);
  if (backfillRow && backfillRow.status !== listStatus) {
    const patchedRow: Conversation = { ...backfillRow, status: listStatus };
    queryClient.setQueryData<Conversation | null>(backfillKey, patchedRow);
  }
}

/**
 * Patch the terminals query cache to include a newly-created terminal.
 *
 * Initializes the cache when cold (``undefined``) rather than skipping:
 * snapshot-on-connect emits a ``session.resource.created`` for every
 * currently-running terminal, so the baseline the old skip was guarding
 * against now arrives over the stream. Seeding here is what lets the
 * terminal count update live even when no ``useTerminals`` is mounted
 * (e.g. the panel is closed) — otherwise the count only moved on the
 * response-end refetch (turn boundary). Idempotent by id.
 */
function applyTerminalCreated(resource: Record<string, unknown>): void {
  const sessionId = resource.session_id;
  if (typeof sessionId !== "string" || !sessionId) return;
  const info = terminalInfoFromResource(resource);
  if (info === null) return;
  if (queryClient === null) return;
  const key = terminalsQueryKey(sessionId);
  // The user closed this shell before its create returned; its launch deletes it.
  if (isClosedDuringLaunch(info.id)) return;
  const current = queryClient.getQueryData<TerminalInfo[]>(key) ?? [];
  if (current.some((t) => t.id === info.id)) return;
  queryClient.setQueryData<TerminalInfo[]>(key, [...current, info]);
}

/**
 * Patch the terminals query cache to drop a deleted terminal.
 *
 * Idempotent: a delete for an unknown id is a no-op.
 */
function applyTerminalDeleted(sessionId: string, resourceId: string): void {
  if (queryClient === null) return;
  const key = terminalsQueryKey(sessionId);
  const current = queryClient.getQueryData<TerminalInfo[]>(key);
  if (current === undefined) return;
  const next = current.filter((t) => t.id !== resourceId);
  if (next.length === current.length) return;
  queryClient.setQueryData<TerminalInfo[]>(key, next);
}

/**
 * Upsert-with-merge a child session into the parent's query cache.
 *
 * The event payload is a PARTIAL ``ChildSessionInfo``: snapshot-on-connect
 * carries the full summary, but live runner deltas carry only what
 * changed (a status delta omits ``last_message_preview``; a preview delta
 * carries only it). So we overlay *present* fields onto the existing row
 * (a status flip keeps the preview, a preview update keeps busy/status),
 * and insert from present fields when the child isn't cached yet. Cold
 * cache (parent not viewed since reload) is a no-op — the eventual
 * ``useChildSessions`` mount pulls a fresh list.
 */
function applyChildSessionUpdated(
  parentId: string,
  childId: string,
  child: Record<string, unknown>,
): void {
  if (queryClient === null) return;
  const key = childSessionsQueryKey(parentId);
  // Initialize a cold cache rather than skipping: snapshot-on-connect
  // sends full child rows over the stream, so seeding here lets child
  // status/preview update live even when no useChildSessions is mounted.
  const current = queryClient.getQueryData<ChildSessionInfo[]>(key) ?? [];

  // Build a patch from only the fields PRESENT in the payload (undefined
  // = "not in this delta, leave as-is"); explicit null is a real value.
  const patch: Partial<ChildSessionInfo> = {};
  const strOrNull = (v: unknown): string | null => (typeof v === "string" ? v : null);
  const strRecordOrEmpty = (v: unknown): Record<string, string> =>
    v && typeof v === "object"
      ? Object.fromEntries(
          Object.entries(v).filter(
            (entry): entry is [string, string] =>
              typeof entry[0] === "string" && typeof entry[1] === "string",
          ),
        )
      : {};
  const errorOrNull = (v: unknown): ChildSessionInfo["last_task_error"] => {
    if (!v || typeof v !== "object") return null;
    const record = v as Record<string, unknown>;
    if (typeof record.code !== "string" || typeof record.message !== "string") return null;
    if (!record.code || !record.message) return null;
    return { code: record.code, message: record.message };
  };
  if (child.title !== undefined) patch.title = strOrNull(child.title);
  if (child.tool !== undefined) patch.tool = strOrNull(child.tool);
  if (child.session_name !== undefined) patch.session_name = strOrNull(child.session_name);
  if (child.task_summary !== undefined) patch.task_summary = strOrNull(child.task_summary);
  if (child.labels !== undefined) patch.labels = strRecordOrEmpty(child.labels);
  if (child.current_task_status !== undefined)
    patch.current_task_status = strOrNull(child.current_task_status);
  if (child.last_task_error !== undefined)
    patch.last_task_error = errorOrNull(child.last_task_error);
  if (child.busy !== undefined) patch.busy = child.busy === true;
  if (child.last_message_preview !== undefined)
    patch.last_message_preview = strOrNull(child.last_message_preview);
  if (child.pending_elicitations_count !== undefined)
    patch.pending_elicitations_count =
      typeof child.pending_elicitations_count === "number" ? child.pending_elicitations_count : 0;

  const idx = current.findIndex((c) => c.id === childId);
  if (idx === -1) {
    // Insert: absent fields default (null / not-busy) until a fuller
    // update (snapshot/refetch) fills them in.
    const inserted: ChildSessionInfo = {
      id: childId,
      title: patch.title ?? null,
      task_summary: patch.task_summary ?? null,
      tool: patch.tool ?? null,
      session_name: patch.session_name ?? null,
      labels: patch.labels ?? {},
      current_task_status: patch.current_task_status ?? null,
      last_task_error: patch.last_task_error ?? null,
      busy: patch.busy ?? false,
      last_message_preview: patch.last_message_preview ?? null,
      pending_elicitations_count: patch.pending_elicitations_count ?? 0,
    };
    queryClient.setQueryData<ChildSessionInfo[]>(key, [inserted, ...current]);
    return;
  }
  const next = [...current];
  next[idx] = { ...current[idx], ...patch };
  queryClient.setQueryData<ChildSessionInfo[]>(key, next);
}

/**
 * Apply `session.*` side effects for each event, then pass it through.
 *
 * `conversationId` is the stream's own conversation — the only reliable routing
 * key, since several events carry no id in their payload. It also keys the raw
 * SSE debug log the execution-logs panel reads.
 */
async function* tapSessionEvents(
  events: AsyncIterable<StreamEvent>,
  conversationId: string,
  onElicitationResolved?: (elicitationId: string) => void,
  beforeTurnEdge?: () => void,
): AsyncIterable<StreamEvent> {
  for await (const event of events) {
    const turnEdge = event.type === "session_status" || event.type === "session_interrupted";
    if (!isConversationDisposed(conversationId)) {
      streamEventRevisions.set(conversationId, (streamEventRevisions.get(conversationId) ?? 0) + 1);
      if (turnEdge) {
        streamTurnEdgeRevisions.set(
          conversationId,
          (streamTurnEdgeRevisions.get(conversationId) ?? 0) + 1,
        );
      }
    }
    if (turnEdge) beforeTurnEdge?.();
    if (event.type === "elicitation_resolved") {
      bumpElicitationVerdictRevision(conversationId, event.elicitationId);
    }
    handleSessionEvent(event, conversationId);
    if (event.type === "elicitation_resolved") {
      onElicitationResolved?.(event.elicitationId);
    }
    pushSseEvent(conversationId, event);
    yield event;
  }
}

/**
 * Force a conversation's `activeResponse` into a terminal state without
 * needing a closure-scoped setter. Mirrors `finalizeActive` but works from the
 * module-scope `handleSessionEvent` boundary.
 *
 * :param conversationId: the conversation whose stream reported this, or
 *     ``null`` to target whichever is active. `activeResponse` is
 *     conversation-scoped, so this lands on that conversation's entry —
 *     a background interrupt settles its OWN turn and leaves the visible
 *     one alone.
 */
function finalizeCurrentActive(
  state: ActiveResponse["state"],
  responseIdOverride?: string,
  conversationId?: string | null,
): void {
  const target = conversationId ?? useChatStore.getState().conversationId;
  setterFor(target)((s) => {
    if (s.activeResponse === null && responseIdOverride === undefined) return {};
    const responseId = s.activeResponse?.responseId ?? responseIdOverride ?? "";
    return {
      activeResponse: { responseId, state, error: null, completedAt: Date.now() },
    };
  });
}

/**
 * Move `activeResponse` to a terminal state. The matching assistant
 * bubble keeps showing the cancelled / failed marker until the next
 * send clears it (`send` nulls `activeResponse` at the start of each
 * new send).
 *
 * `responseIdOverride` is used by error paths when activeResponse's
 * `responseId` was never populated (e.g. send threw before any
 * response.created fired). Pass `null` to leave the value untouched.
 */
function finalizeActive(
  set: Setter,
  state: ActiveResponse["state"],
  error: string | null,
  responseIdOverride?: string | null,
): void {
  set((s) => {
    if (s.activeResponse === null && !responseIdOverride) return {};
    const responseId = s.activeResponse?.responseId ?? responseIdOverride ?? "";
    return {
      activeResponse: { responseId, state, error, completedAt: Date.now() },
    };
  });
}

interface StreamNotice {
  code: string;
  title: string;
  message: string;
}

/** The stream dropped and retries gave up; reloading the page reconnects it. */
const CONNECTION_NOTICE: StreamNotice = {
  code: "stream_unavailable",
  title: "The live connection to the assistant is unavailable",
  message: "Reload the page to reconnect.",
};
/** The sign-in expired, which only a fresh top-level page can renew. */
const SIGN_IN_NOTICE: StreamNotice = {
  code: SIGN_IN_EXPIRED_CODE,
  title: "Your sign-in expired",
  message: "Reload the page to sign in again.",
};

/**
 * Whether repeated failed opens point at an expired sign-in, which retrying cannot
 * fix. A probe that never answers reads as not expired, and the loop keeps retrying.
 */
async function streamSignInExpired(
  id: string,
  failedOpens: number,
  signal: AbortSignal,
): Promise<boolean> {
  if (failedOpens < SIGN_IN_PROBE_AFTER_FAILED_OPENS) return false;
  // AbortSignal.any is missing on older Safari and iOS, so forward both aborts by hand.
  const probe = new AbortController();
  const abortProbe = () => probe.abort();
  signal.addEventListener("abort", abortProbe, { once: true });
  try {
    const expired = await withReadTimeout((probeSignal) => {
      probeSignal.addEventListener("abort", abortProbe, { once: true });
      return isSignInExpired(probe.signal);
    }).catch(() => false);
    return expired && !signal.aborted && !isConversationDisposed(id);
  } finally {
    signal.removeEventListener("abort", abortProbe);
  }
}

/**
 * Fail the live turn once its stream is gone for good. A status the bubble can
 * show (`error`) gets the standalone card only when no bubble can show it; a
 * null `error` (a login-page give-up) always gets the card. A settled turn keeps
 * its outcome.
 */
function failUnavailableStream(
  set: Setter,
  error: string | null,
  notice: StreamNotice = CONNECTION_NOTICE,
): void {
  set((s) => {
    const live = s.activeResponse?.state === "streaming" ? s.activeResponse : null;
    const failed =
      live === null ? null : { ...live, state: "failed" as const, error, completedAt: Date.now() };
    const blocks = s.blocks.filter(
      (block) =>
        block.type !== "error" ||
        (block.code !== CONNECTION_NOTICE.code && block.code !== SIGN_IN_NOTICE.code),
    );
    const hasVisibleFailure =
      failed !== null &&
      error !== null &&
      buildBubbles(blocks, failed).some(
        (bubble) => bubble.kind === "assistant" && bubble.responseId === failed.responseId,
      );
    if (hasVisibleFailure) {
      return blocks.length === s.blocks.length
        ? { activeResponse: failed }
        : { activeResponse: failed, blocks };
    }
    return {
      ...(failed !== null ? { activeResponse: failed } : {}),
      blocks: [
        ...blocks,
        { ...makeClientErrorBlock(notice.message, notice.code), title: notice.title },
      ],
    };
  });
}

/**
 * A client-only {@link ErrorBlock} for a send that failed before any turn
 * started (so no server `response.error` / `last_task_error` will ever
 * render it). Ephemeral — it lives only in `blocks` and is dropped on the
 * next `switchTo` / rebind, matching the transient nature of the failure.
 */
function makeClientErrorBlock(message: string, code: string): ErrorBlock {
  return {
    type: "error",
    ctx: { agent: null, depth: 0, turn: 0, timestamp: 0, responseId: "", itemId: null },
    message,
    source: "",
    code,
  };
}

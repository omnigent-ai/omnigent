// Runtime companion to the `ConversationState` type: its key set and its
// initial values.
//
// Both are derived from the type via exhaustive records, so adding a field to
// `ConversationState` fails the build here rather than silently skipping the
// split or the reset. The key set is what `createConversationStore`'s setter
// uses to route a patch — a key missing from it would write conversation state
// onto the app-global store instead, where it would look correct until a second
// conversation existed.

import { createA2uiSessionIndex } from "@/lib/a2uiSurfaces";
import type { ConversationState } from "./chatStore";

// Exhaustive by construction: `Record<keyof ConversationState, true>` rejects a
// missing key and a stale one.
const CONVERSATION_STATE_KEY_MAP: Record<keyof ConversationState, true> = {
  blocks: true,
  loadedItemIds: true,
  pendingUserMessages: true,
  failedUploads: true,
  settledShellInputs: true,
  settledCommandIds: true,
  activeResponse: true,
  interruptedResponseIds: true,
  status: true,
  sessionStatus: true,
  backgroundTaskCount: true,
  backgroundTasks: true,
  backgroundAgents: true,
  blockedOn: true,
  streamShowsRunning: true,
  stopRequested: true,
  isNativeTerminalSession: true,
  nativeVendorOwnsModel: true,
  boundAgentId: true,
  boundAgentName: true,
  loadingConversation: true,
  conversationLoadError: true,
  sessionModelOverride: true,
  sessionReasoningEffort: true,
  sessionModelSeeded: true,
  sessionHostId: true,
  costControlModeOverride: true,
  subagentRoutingOverride: true,
  codexPlanMode: true,
  claudePermissionMode: true,
  codexApprovalMode: true,
  hasMoreHistory: true,
  loadingMoreHistory: true,
  oldestItemId: true,
  llmModel: true,
  pendingModelChange: true,
  sessionHarness: true,
  subAgentName: true,
  contextWindow: true,
  tokensUsed: true,
  sessionCostUsd: true,
  sessionUsageByModel: true,
  sessionUsageLoading: true,
  gitBranch: true,
  todos: true,
  codexModelOptions: true,
  terminalPending: true,
  viewers: true,
  sandboxStatus: true,
  sandboxActionDismissed: true,
  startupPending: true,
  failedInputs: true,
  mcpStartup: true,
  mcpStartupLaunch: true,
  btwSidechat: true,
  a2uiOpenSurfaces: true,
  a2uiFetchedMutations: true,
  a2uiFetchFailures: true,
  a2uiClosedInstanceIds: true,
  a2uiUnlistedAccepts: true,
  a2uiIndex: true,
  abortController: true,
  runnerLaunchedAt: true,
  failedSendDraft: true,
  pendingRetryStableId: true,
  restoredSendDraft: true,
  sendLatchedAt: true,
  sendLatchSeenRunning: true,
  historyGeneration: true,
  awaitingSideChatFor: true,
};

const CONVERSATION_STATE_KEYS = new Set<string>(Object.keys(CONVERSATION_STATE_KEY_MAP));

/** Whether `key` names conversation-scoped state (vs. app-global or an action). */
export function isConversationStateKey(key: string | symbol): key is keyof ConversationState {
  return typeof key === "string" && CONVERSATION_STATE_KEYS.has(key);
}

/**
 * A conversation's state before anything is bound — what a cold load starts
 * from, and what `switchTo` used to reset the single active slot to.
 */
export function createInitialConversationState(): ConversationState {
  return {
    blocks: [],
    loadedItemIds: [],
    pendingUserMessages: [],
    failedUploads: [],
    settledShellInputs: [],
    settledCommandIds: [],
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
    llmModel: null,
    pendingModelChange: null,
    sessionHarness: null,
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
    viewers: [],
    sandboxStatus: null,
    sandboxActionDismissed: null,
    startupPending: false,
    failedInputs: [],
    mcpStartup: null,
    mcpStartupLaunch: { pending: false, dismissed: false },
    btwSidechat: null,
    a2uiOpenSurfaces: [],
    a2uiFetchedMutations: [],
    a2uiFetchFailures: [],
    a2uiClosedInstanceIds: [],
    a2uiUnlistedAccepts: [],
    a2uiIndex: createA2uiSessionIndex(),
    abortController: null,
    runnerLaunchedAt: null,
    failedSendDraft: null,
    pendingRetryStableId: null,
    restoredSendDraft: null,
    sendLatchedAt: null,
    sendLatchSeenRunning: null,
    historyGeneration: 0,
    awaitingSideChatFor: null,
  };
}

/**
 * The unsent work a conversation rebuild or rekey must carry over: sends the server has not
 * acknowledged, and uploads parked on their bubbles. Every site that drops or rebuilds an entry
 * uses this, so no path can carry one list and miss the other.
 */
export function unsentWorkOf(
  state: Pick<ConversationState, "pendingUserMessages" | "failedUploads">,
): Pick<ConversationState, "pendingUserMessages" | "failedUploads"> {
  return {
    pendingUserMessages: state.pendingUserMessages.filter((p) => p.posted !== true),
    failedUploads: state.failedUploads,
  };
}

/** Whether a carried set of unsent work holds anything. */
export function hasUnsentWorkToCarry(
  carried: Pick<ConversationState, "pendingUserMessages" | "failedUploads">,
): boolean {
  return carried.pendingUserMessages.length > 0 || carried.failedUploads.length > 0;
}

import { SelectionPopup } from "./SelectionPopup";
import { EditSentMessageContext, useEditSentMessage } from "./editSentMessage";
import { SideChatSettings } from "./SideChatSettings";
import { AssistantPresentationContext, type ChatPresentation } from "./assistantPresentation";
import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
  type RefObject,
} from "react";
import { CornerUpLeftIcon, MessagesSquareIcon, TriangleAlertIcon } from "lucide-react";
import { toast } from "sonner";
import { useIsMutating, useQueryClient } from "@tanstack/react-query";
import { type AnyBlock, orderedTranscriptItemIds } from "@/lib/blocks";
import { getCurrentAuthorId } from "@/lib/identity";
import { CHAT_COLUMN_WIDTH } from "@/pages/chatLayout";
import type {
  ComposerKeyboardEvent,
  ComposerPasteEvent,
  ComposerTextTarget,
} from "@/components/composer/engine/composerInput";
import { cn } from "@/lib/utils";
import { foldBackgroundTurns } from "@/lib/backgroundTurns";
import { LEVEL_OWNER } from "@/lib/permissionsApi";
import {
  type Bubble,
  type BubbleCache,
  buildBubbles,
  createBubbleCache,
  liveCandidateAssistantIndex,
} from "@/lib/renderItems";
import {
  BubbleView,
  ConversationHistoryAutoLoader,
  HistoryLoadingIndicator,
  JumpToTopButton,
  WorkingIndicatorRow,
  bubbleKey,
  collectBubbleMarkdown,
  computeIsWorking,
  computeIsTurnActive,
  reorderCommittedRequestElicitations,
  shouldShowWorkingIndicator,
  stripGatedSubagentRoutingChips,
  withUncommittedUserBubbles,
} from "@/components/chat/chatBubbleParts";
import {
  ChatComposer,
  ComposerFeedbackRow,
  ComposerSendButton,
  type ComposerKeyIntent,
} from "@/components/composer/ChatComposer";
import { ComposerAddMenu } from "@/components/composer/ComposerAddMenu";
import { ComposerContextRing, contextUsedPercent } from "@/components/composer/ComposerContextRing";
import {
  COMPOSER_TAIL_INPUT_ID,
  composerTargetElement,
  isComposerInput,
} from "@/components/composer/engine/composerInput";
import { useRequestedComposerEngine } from "@/components/composer/engine/composerEnginePolicy";
import { ComposerMicButton } from "@/components/ComposerMicButton";
import { FileMentionMenu } from "@/components/FileMentionMenu";
import {
  BUILTIN_SLASH_COMMANDS,
  SlashCommandMenu,
  isSlashCommandText,
  matchSlashCommandInvocation,
  skillDisplayNames,
  skillMenuDescription,
} from "@/components/SlashCommandMenu";
import { ComposerAttachments } from "@/components/ComposerAttachments";
import { ComposerLocalReviewChips } from "@/components/composer/ComposerLocalReviewChips";
import { ReplyDraftBlocks } from "@/components/composer/ReplyDraftBlocks";
import { Button } from "@/components/ui/button";
import { TooltipProvider } from "@/components/ui/tooltip";
import {
  EMPTY_SIDE_CHAT_COMPOSER,
  ensureConversationStreamed,
  gridCellComposerKey,
  holdsInitialDraft,
  isCompactControl,
  type QueuedMessage,
  rejectBusyCompact,
  restoredSendDraftUnchanged,
  takeFailedSendDraft,
  type SideChatComposerDraft,
  useChatStore,
} from "@/store/chatStore";
import { conversationRegistry } from "@/store/conversationRegistry";
import { RunnerStartingIndicator, SandboxActionBanner } from "@/pages/ChatIndicators";
import { QueuedMessagesStrip } from "@/pages/QueuedMessagesStrip";
import { DesignOutboxStrip } from "@/components/BrowserPane/designTools/LazyDesignOutboxStrip";
import { readAlwaysSteer } from "@/lib/alwaysSteerPreferences";
import { type ComposerSendOptions, shouldQueueSend } from "@/lib/messageQueue";
import { attachmentAccept, clipboardFiles, validateAttachments } from "@/lib/attachments";
import { insertPastedText } from "@/lib/composerText";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { useConversationEntryState } from "@/hooks/useConversationEntryState";
import { useAutoGrowTextarea } from "@/hooks/useAutoGrowTextarea";
import { useDictationInsert } from "@/hooks/useDictationInsert";
import { useDismissOnEscape } from "@/hooks/useDismissOnEscape";
import { useSession } from "@/hooks/useSession";
import type { Session } from "@/lib/types";
import { useChildSessions } from "@/hooks/useChildSessions";
import { useMentionBrowser } from "@/hooks/useMentionBrowser";
import { useMentionListings } from "@/hooks/useMentionListings";
import { useWorkspaceEnvironment } from "@/hooks/useWorkspaceChangedFiles";
import { useSkills } from "@/hooks/useSkills";
import { useTypeToComposer } from "@/hooks/useTypeToComposer";
import { useSlashCompletion } from "@/hooks/useSlashCompletion";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useFileMentionHarnesses } from "@/lib/agentLabels";
import { skillInvocationPrefix } from "@/lib/harnessSetup";
import {
  nativeShellHarness,
  ownerOnlyShellHarness,
  useComposerHighlight,
  usePublishComposerCommands,
} from "@/components/composer/composerHighlight";
import { isNativeTerminalSession } from "@/lib/nativeCodingAgents";
import { isPermissionModeCycleKey } from "@/lib/permissionModeCycle";
import {
  isSideChatCommand,
  sideChatSettingsMutationKey,
  usesNativeSideChatFork,
} from "@/lib/sideChat";
import { parentIdFromLabels } from "@/lib/sessionHost";
import { readOnlyReasonForSessionLabels } from "@/lib/sessionCapabilities";
import {
  appendReplyQuote,
  removeReplyQuote,
  restoreReplyDraft,
  serializeReplyDraft,
  snapshotReplyDraft,
} from "@/lib/replyDraft";
import {
  buildOutgoingMessage,
  carriesMessageContext,
  type ComposerSendContext,
} from "@/lib/outgoingComposerMessage";
import {
  composerInlineMentions,
  detectMentionAt,
  harnessSupportsFileMentions,
  mergeTaggedDrafts,
  presentTaggedMentions,
  recallFileMentions,
  recallSessionMentions,
  type MentionState,
  type TaggedMentions,
} from "@/lib/composerMentions";
import { clearLocalReviewContexts } from "@/lib/localReviewContext";
import {
  getSessionDraft,
  setSessionMentions,
  useSessionMentions,
  useSessionReviewComments,
} from "@/lib/sessionDrafts";
import { interrupt } from "@/lib/sessionsApi";
import { ConversationScopeContext } from "@/components/chat/conversationScope";

/** The block field that marks it as copied into a side chat. */
interface CopiedBlock {
  ctx?: { itemId?: string | null };
}

/** Leading side-chat id characters on items it copied; the server's `SIDE_CHAT_COPY_ID_PREFIX_LEN`. */
const SIDE_CHAT_COPY_ID_PREFIX_LEN = 12;

/** Prefix marking a reply the user sent back from a side chat to its main session. */
export const SEND_TO_MAIN_PREFIX = "[From my side chat]";

/** Send a side chat's latest reply to its main session, queued behind any running turn. */
function SendToMainButton({ childId, bubble }: { childId: string; bubble: Bubble | undefined }) {
  const { session } = useSession(isPendingSideChat(childId) ? null : childId);
  const parentId = session?.sideChatParentId ?? parentIdFromLabels(session?.labels) ?? null;
  const { session: parent } = useSession(parentId);
  const [sentText, setSentText] = useState<string | null>(null);
  const text = bubble?.kind === "assistant" ? collectBubbleMarkdown(bubble.items).trim() : "";
  if (!parentId || !parent?.agentId || !text) return null;
  const sent = sentText === text;
  return (
    <div className="flex justify-start">
      <Button
        type="button"
        variant="ghost"
        size="sm"
        disabled={sent}
        data-testid="side-chat-send-to-main"
        title="Send this reply to the main chat. It waits until the main chat's current turn ends."
        onClick={() => {
          setSentText(text);
          useChatStore
            .getState()
            .send(`${SEND_TO_MAIN_PREFIX}\n${text}`, parent.agentId, [], {
              pinnedConversationId: parentId,
            })
            .then(
              () => toast("Sent to the main chat. It will read it after its current turn."),
              () => {
                setSentText(null);
                toast("Couldn't send to the main chat. Try again.");
              },
            );
        }}
      >
        <CornerUpLeftIcon />
        {sent ? "Sent to main" : "Send to main"}
      </Button>
    </div>
  );
}

/** A `pending:` tab has no child session yet; its first send creates the fork. */
function isPendingSideChat(id: string): boolean {
  return id.startsWith("pending:");
}

/**
 * A grid cell's message text with its session and file tags recalled as tokens, as the
 * full-screen composer does; `quoteBefores` recalls quote cards' text the same way. Used
 * by every grid path that restores a sent or queued message.
 */
function recallGridDraft(
  text: string,
  quoteBefores: readonly string[] = [],
): { text: string; quoteBefores: string[]; mentions: TaggedMentions | undefined } {
  const sessions = recallSessionMentions(text, quoteBefores);
  const sessionTokens = sessions.sessions.map((session) => session.token!);
  // One tag list across the segments, so a file named in two of them keeps one token.
  let mentions: TaggedMentions = { files: [], sessions: sessions.sessions };
  const segments = [sessions.main, ...sessions.others].map((segment) => {
    const files = recallFileMentions(segment, sessionTokens);
    const merged = mergeTaggedDrafts(mentions, {
      text: files.text,
      mentions: { files: files.files, sessions: [] },
    });
    mentions = merged.mentions!;
    return merged.text;
  });
  const tagged = mentions.files.length > 0 || mentions.sessions.length > 0;
  return {
    text: segments[0]!,
    quoteBefores: segments.slice(1),
    mentions: tagged ? mentions : undefined,
  };
}

/**
 * A grid cell's edited message: its session tags come back as tokens, as in the
 * full-screen composer, and the tags the cell held before are dropped.
 */
function loadRecalledGridText(childId: string, text: string): void {
  const composerKey = gridCellComposerKey(childId);
  const recalled = recallGridDraft(text);
  // Text first: the shared draft keeps only tags whose token the new text has.
  useChatStore.getState().updateSideChatComposer(composerKey, (current) => ({
    ...current,
    text: recalled.text,
    files: [],
    quotes: [],
    autoFocus: true,
  }));
  setSessionMentions(childId, recalled.mentions);
}

/**
 * A queued grid message as its composer draft: quote cards kept, tags recalled as tokens.
 * The caller writes `mentions` with `setSessionMentions` after the draft's text.
 */
function recallGridQueuedDraft(message: Pick<QueuedMessage, "text" | "replyDraft">) {
  const restored = restoreReplyDraft(message.text, message.replyDraft);
  const recalled = recallGridDraft(
    restored.text,
    restored.quotes.map((quote) => quote.before),
  );
  return {
    draft: {
      text: recalled.text,
      quotes: restored.quotes.map((quote, index) => ({
        ...quote,
        before: recalled.quoteBefores[index]!,
      })),
    },
    mentions: recalled.mentions,
  };
}

const TEXT_INPUT_TYPES = new Set(["text", "search", "email", "url", "password", "number", "tel"]);

/** A text field other than `own`: typing there must not be interrupted by a focus request. */
function isOtherTextInput(target: EventTarget | null, own: ComposerTextTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false;
  if (own !== null && target === composerTargetElement(own)) return false;
  if (target instanceof HTMLInputElement) return TEXT_INPUT_TYPES.has(target.type);
  return (
    isComposerInput(target) ||
    target instanceof HTMLTextAreaElement ||
    target.matches('[contenteditable]:not([contenteditable="false"])')
  );
}

// The forked-in item ids to hide are captured once per child and PERSISTED, so
// leaving the tab (which unmounts this pane) or reloading doesn't recapture the
// side chat's own completed turns as inherited history and blank the transcript.
// ponytail: one small localStorage key per child; entries are tiny id lists,
// orphaned on child deletion — prune only if this ever grows.
function inheritedBoundaryKey(childId: string): string {
  return `omnigent.sideChatInherited:${childId}`;
}
function readInheritedBoundary(childId: string): Set<string> | null {
  try {
    const raw = localStorage.getItem(inheritedBoundaryKey(childId));
    return raw ? new Set(JSON.parse(raw) as string[]) : null;
  } catch {
    return null;
  }
}
function writeInheritedBoundary(childId: string, ids: Set<string>): void {
  try {
    localStorage.setItem(inheritedBoundaryKey(childId), JSON.stringify([...ids]));
  } catch {
    // Storage disabled/full — the boundary just won't survive a reload.
  }
}

/** A grid cell's extra composer controls, and its Shift+Tab permission cycle. */
interface GridComposerSlots {
  workspace?: ReactNode;
  placeholder?: string;
  sendDisabledReason?: string;
  leading?: ReactNode;
  trailing?: ReactNode;
  /** Steps the cell's permission mode; returns whether it took the key. */
  cyclePermissionMode?: () => boolean;
}

const NO_TAGGED_MENTIONS: TaggedMentions = { files: [], sessions: [] };

// Accurate for every harness: a side chat is a fork that stays out of the main
// thread. It is NOT reliably ephemeral — a non-Codex side chat is a persisted
// fork (hidden from the sidebar), so the copy doesn't promise it disappears.
const EMPTY_STATE_BODY = "Ask a question here without affecting the main conversation.";

/**
 * A scoped chat surface for a side-chat, rendered as a Workspace-rail tab beside
 * the still-active main chat.
 *
 * Two phases keyed by `childId`:
 * - **pending** (`pending:*`, no fork yet): shows the empty state + a composer;
 *   the first send calls `onStart`, which creates the fork.
 * - **live** (a real child conversation): streams the child's own registry entry
 *   (not the root store, which only projects the active conversation), reusing
 *   the main transcript's bubble pipeline. The forked-in history is hidden so
 *   the side chat starts visually empty — like Codex's native fork — while the
 *   agent still has the full context. Follow-ups send to the child via
 *   `pinnedConversationId`.
 *
 * @param childId The child conversation id, or a `pending:` placeholder.
 * @param onStart Create the fork from a pending tab's first message.
 */
/**
 * *blocks* without those from the items in *hidden* or the tool calls in *hiddenCalls*; the
 * same array when none are hidden.
 */
export function withoutHiddenItems(
  blocks: AnyBlock[],
  hidden: ReadonlySet<string> | undefined,
  hiddenCalls?: ReadonlySet<string>,
): AnyBlock[] {
  if (!hidden?.size && !hiddenCalls?.size) return blocks;
  return blocks.flatMap((block): AnyBlock[] => {
    const id = (block as CopiedBlock).ctx?.itemId;
    if (typeof id === "string" && hidden?.has(id)) return [];
    if (!hiddenCalls?.size) return [block];
    if (block.type === "tool_result") return hiddenCalls.has(block.callId) ? [] : [block];
    if (block.type !== "tool_group") return [block];
    const executions = block.executions.filter((execution) => !hiddenCalls.has(execution.callId));
    if (executions.length === block.executions.length) return [block];
    return executions.length === 0 ? [] : [{ ...block, executions }];
  });
}

export function SideChatPane({
  childId,
  selectionParentId,
  onStart,
  pendingHarness,
  readOnly: restoredReadOnly = false,
  fullSession = false,
  evenComposerPadding = false,
  transcriptTopInset,
  gridComposer,
  presentation,
  column = false,
}: {
  childId: string;
  selectionParentId?: string;
  onStart?: (text: string) => Promise<void>;
  /** A pending tab's parent harness, which its fork runs. */
  pendingHarness?: string | null;
  /** Show the transcript without a composer when the viewer cannot edit. */
  readOnly?: boolean;
  /** Display an existing session with its complete history and scoped composer. */
  fullSession?: boolean;
  /** Space below the composer matches its sides, for a pane that frames it on all edges. */
  evenComposerPadding?: boolean;
  /** Extra room above the transcript, as a CSS length, for a header laid over it. */
  transcriptTopInset?: string;
  /**
   * A grid cell's composer: one row tall, with the cell session's controls. It sends
   * the session's shared draft (tags, review comments) as the full-screen composer does.
   */
  gridComposer?: GridComposerSlots;
  presentation?: ChatPresentation;
  /** Lay the messages and composer out in a session's centred reading column. */
  column?: boolean;
}) {
  const pending = isPendingSideChat(childId);
  const columnClassName = column ? cn("mx-auto w-full", CHAT_COLUMN_WIDTH) : undefined;
  // A grid cell edits its own composer entry, apart from a sub-agent tab of the same id.
  const composerKey = gridComposer ? gridCellComposerKey(childId) : childId;
  // Review comments are part of a grid cell's draft, so replacing the draft asks first.
  const draftReviewComments = useSessionReviewComments(gridComposer ? childId : null);
  const starting = useChatStore((s) => s.sideChatComposers[composerKey]?.starting ?? false);
  const {
    session,
    isLoading: sessionLoading,
    error: sessionError,
  } = useSession(pending ? null : childId);
  const { session: draftSource } = useSession(pending ? (selectionParentId ?? null) : null);
  const readOnly =
    restoredReadOnly ||
    (session?.labels?.["omnigent.closed"] === "true" &&
      readOnlyReasonForSessionLabels(session, null) !== null);
  useLayoutEffect(() => {
    if (!selectionParentId || readOnly || starting) return;
    const target = { childId, parentId: selectionParentId };
    useChatStore.setState({ sideChatSelectionTarget: target });
    return () => {
      if (useChatStore.getState().sideChatSelectionTarget === target) {
        useChatStore.setState({ sideChatSelectionTarget: null });
      }
    };
  }, [childId, selectionParentId, readOnly, starting]);
  // Open the child's stream once (real tabs only) so it hydrates and streams
  // here. The store guards a double-bind and re-binds a failed entry, so
  // re-mounts / tab switches / retries are cheap.
  useEffect(() => {
    if (!pending) void ensureConversationStreamed(childId);
  }, [pending, childId]);
  // A real tab reads the child entry; a pending tab has none (null → empty).
  const state = useConversationEntryState(pending ? null : childId);
  const {
    blocks,
    loadedItemIds,
    activeResponse,
    interruptedResponseIds,
    pendingUserMessages,
    failedUploads,
    failedInputs,
    subagentRoutingOverride,
    sessionStatus,
    sessionHarness,
    boundAgentId,
    loadingConversation,
    conversationLoadError,
  } = state;
  // Edit on this tab's own messages copies their text into this tab's composer. It
  // has no "@"-mention picker, so mentions come back as their attachment markers.
  const { editMessage: editSentMessage, confirmDialog: replaceDraftDialog } = useEditSentMessage({
    target: childId,
    canAccept: () => !readOnly && !starting,
    hasDraft: () => {
      const draft = useChatStore.getState().sideChatComposers[composerKey];
      return Boolean(
        (draft && (draft.text.trim() || draft.files.length || draft.quotes?.length)) ||
        draftReviewComments.length > 0,
      );
    },
    loadText: (text) => {
      if (gridComposer) {
        loadRecalledGridText(childId, text);
        return;
      }
      useChatStore.getState().updateSideChatComposer(composerKey, (current) => ({
        ...current,
        text,
        files: [],
        quotes: [],
        autoFocus: true,
      }));
    },
    focusComposer: () =>
      useChatStore.getState().updateSideChatComposer(composerKey, (current) => ({
        ...current,
        autoFocus: true,
      })),
  });

  // Hide the forked-in history: snapshot the item ids present once hydration
  // settles, then render only what arrives after (the side chat's own turns).
  // GENERIC forks only — they copy the parent transcript. A native Codex child
  // already holds only its own turns (context lives in the native thread), so
  // filtering there would wrongly hide the side chat's first question.
  const filterHistory = !fullSession && !usesNativeSideChatFork(sessionHarness);
  // A newer side chat's copied items have ids starting with its own id's first 12
  // characters, so every device hides exactly the copied history; older ones use
  // this browser's snapshot.
  const copiedIdPrefix = childId.slice(0, SIDE_CHAT_COPY_ID_PREFIX_LEN);
  // Until the snapshot says which rule applies, show nothing and persist nothing.
  const awaitingRule = filterHistory && !pending && sessionLoading;
  const useLocalBoundary =
    filterHistory &&
    !pending &&
    !sessionLoading &&
    !sessionError &&
    session !== null &&
    !session.sideChatParentId;
  // Load the persisted boundary when the child changes (mount / rekey); the
  // in-mount ref avoids re-reading storage every render and tracks whether we've
  // actually observed a load run, so we don't capture a boundary on the initial
  // pre-load render.
  const boundaryRef = useRef<{
    childId: string;
    // `undefined` until this browser's stored boundary has been read.
    ids: Set<string> | null | undefined;
    loadSeen: boolean;
    loadedIds: Set<string> | null;
  } | null>(null);
  if (boundaryRef.current === null || boundaryRef.current.childId !== childId) {
    boundaryRef.current = { childId, ids: undefined, loadSeen: false, loadedIds: null };
  }
  if (filterHistory && !pending && boundaryRef.current.ids === undefined) {
    boundaryRef.current.ids = readInheritedBoundary(childId);
  }
  if (loadingConversation) boundaryRef.current.loadSeen = true;
  // Snapshot at hydration, before a slow metadata lookup can include new turns.
  if (
    filterHistory &&
    !pending &&
    boundaryRef.current.loadedIds === null &&
    boundaryRef.current.loadSeen &&
    !loadingConversation &&
    conversationLoadError === null
  ) {
    boundaryRef.current.loadedIds = new Set(
      blocks
        .map((b) => (b as CopiedBlock).ctx?.itemId)
        .filter((id): id is string => typeof id === "string"),
    );
  }
  if (
    useLocalBoundary &&
    boundaryRef.current.ids === null &&
    boundaryRef.current.loadedIds !== null
  ) {
    boundaryRef.current.ids = boundaryRef.current.loadedIds;
    writeInheritedBoundary(childId, boundaryRef.current.ids);
  }
  const inherited = session?.sideChatParentId ? null : (boundaryRef.current.ids ?? null);
  const hiddenItemIds = presentation?.hiddenItemIds;
  const hiddenCallIds = presentation?.hiddenCallIds;
  const hidesBlock = presentation?.hidesBlock;
  const visibleBlocks = useMemo(() => {
    if (awaitingRule) return [];
    const unhidden = withoutHiddenItems(blocks, hiddenItemIds, hiddenCallIds);
    const shown = hidesBlock ? unhidden.filter((block) => !hidesBlock(block)) : unhidden;
    if (!filterHistory) return shown;
    return shown.filter((b) => {
      const id = (b as CopiedBlock).ctx?.itemId;
      return !(typeof id === "string" && (id.startsWith(copiedIdPrefix) || inherited?.has(id)));
    });
  }, [
    blocks,
    hiddenItemIds,
    hiddenCallIds,
    hidesBlock,
    inherited,
    filterHistory,
    copiedIdPrefix,
    awaitingRule,
  ]);

  const bubbleCacheRef = useRef<BubbleCache>(createBubbleCache());
  const bubbles = useMemo<Bubble[]>(() => {
    const committed = stripGatedSubagentRoutingChips(
      reorderCommittedRequestElicitations(
        buildBubbles(
          visibleBlocks,
          activeResponse,
          bubbleCacheRef.current,
          interruptedResponseIds,
          computeIsWorking(sessionStatus),
        ),
      ),
      subagentRoutingOverride,
    );
    // A session opened in a grid shows its undelivered startup messages too.
    // Inherited items stay as invisible anchors even when their bubbles are hidden.
    return withUncommittedUserBubbles(
      committed,
      pendingUserMessages,
      failedInputs,
      getCurrentAuthorId(),
      failedUploads,
      failedInputs.length > 0 ? orderedTranscriptItemIds(loadedItemIds, visibleBlocks) : [],
    );
  }, [
    visibleBlocks,
    loadedItemIds,
    activeResponse,
    interruptedResponseIds,
    pendingUserMessages,
    failedUploads,
    failedInputs,
    subagentRoutingOverride,
    sessionStatus,
  ]);

  // Rows as drawn: an orchestrator's automatic turns fold into background-update strips.
  const rows = useMemo(() => foldBackgroundTurns(bubbles), [bubbles]);
  const lastAssistantIndex = liveCandidateAssistantIndex(rows);
  const showsWorking =
    (!readOnly || fullSession) &&
    (starting || computeIsTurnActive(sessionStatus, state.status === "streaming"));
  // Background shells can outlive the child's turn; the indicator shows them.
  const showsBackgroundTasks = (!readOnly || fullSession) && state.backgroundTaskCount > 0;
  // A full session shows its sandbox launch as the session page does: the stage, not
  // Working, shows a send waiting on the sandbox, and a failed launch replaces Working.
  const launch = fullSession ? state.sandboxStatus : null;
  const launchInFlight = launch !== null && launch.stage !== "failed";
  const showsWorkingRow =
    launch?.stage !== "failed" &&
    shouldShowWorkingIndicator(
      (launchInFlight ? computeIsWorking(sessionStatus) : showsWorking) || showsBackgroundTasks,
      bubbles,
    );
  // Native interruption needs an observed turn; local streaming can start before one exists.
  const interruptReady =
    !usesNativeSideChatFork(sessionHarness) || activeResponse?.state === "streaming";

  // Keep the newest content in view until the reader scrolls up; sending
  // follows the tail again. A side chat is short and non-virtualized, so a
  // bottom sentinel scrolled on each change is enough.
  const transcriptRef = useRef<HTMLDivElement | null>(null);
  const [transcriptElement, setTranscriptElement] = useState<HTMLDivElement | null>(null);
  const [transcriptContainer, setTranscriptContainer] = useState<HTMLDivElement | null>(null);
  const attachTranscript = useCallback((element: HTMLDivElement | null) => {
    transcriptRef.current = element;
    setTranscriptElement(element);
  }, []);
  const paneRef = useRef<HTMLDivElement>(null);
  const listRef = useRef<HTMLDivElement>(null);
  const bottomRef = useRef<HTMLDivElement>(null);
  const followTail = useRef(true);
  const stopFollowing = useCallback(() => {
    followTail.current = false;
  }, []);
  const scroller = useMemo(
    () => (transcriptElement ? { el: transcriptElement, stopScroll: stopFollowing } : null),
    [transcriptElement, stopFollowing],
  );
  useEffect(() => {
    if (followTail.current) bottomRef.current?.scrollIntoView({ block: "end" });
  }, [bubbles.length, activeResponse]);
  const followSentMessage = useCallback(() => {
    followTail.current = true;
    bottomRef.current?.scrollIntoView({ block: "end" });
  }, []);

  const loadFailed = !pending && conversationLoadError !== null && bubbles.length === 0;
  const isEmpty =
    bubbles.length === 0 &&
    !loadingConversation &&
    !loadFailed &&
    !showsWorking &&
    !showsBackgroundTasks;
  const showsList =
    !loadFailed && !(fullSession && loadingConversation && bubbles.length === 0) && !isEmpty;
  // A reply's markdown can grow after the render that changed it (streaming
  // updates commit in a transition), so follow the list's size too.
  useEffect(() => {
    const list = listRef.current;
    if (!list || typeof ResizeObserver === "undefined") return;
    const observer = new ResizeObserver(() => {
      if (followTail.current) bottomRef.current?.scrollIntoView({ block: "end" });
    });
    observer.observe(list);
    return () => observer.disconnect();
  }, [showsList]);

  const startSideChat = async (text: string) => {
    if (!onStart) return;
    // Keep the in-flight tab locked across tab switches and drawer remounts.
    useChatStore.getState().updateSideChatComposer(composerKey, (current) => ({
      ...current,
      starting: true,
    }));
    try {
      await onStart(text);
      // The quoted selection now travels with the fork's first message.
      useChatStore.getState().clearSideChatDraft(childId);
    } catch {
      // Re-enable the composer while preserving the draft for retry.
      useChatStore.getState().updateSideChatComposer(composerKey, (current) => ({
        ...current,
        starting: false,
      }));
    }
  };

  const assistantPresentation = useMemo(
    () => ({
      identity: presentation?.assistant,
      extras: presentation?.responseExtras?.(bubbles),
    }),
    [presentation, bubbles],
  );

  return (
    <ConversationScopeContext.Provider value={childId}>
      <AssistantPresentationContext.Provider value={assistantPresentation}>
        {/* Keys pressed in here belong to the side chat, not the parent's question. */}
        {/* Focusable, so a click in a side chat's transcript keeps the keyboard in it. */}
        <div
          ref={paneRef}
          tabIndex={fullSession ? undefined : -1}
          className={cn(
            "side-chat-backdrop flex h-full min-h-0 flex-col",
            !fullSession && "outline-none",
          )}
          data-side-chat-pane=""
        >
          {replaceDraftDialog}
          {presentation?.header && (
            <div
              className="shrink-0"
              style={transcriptTopInset ? { paddingTop: transcriptTopInset } : undefined}
            >
              {presentation.header(isEmpty)}
            </div>
          )}
          <div ref={setTranscriptContainer} className="relative flex min-h-0 flex-1 flex-col">
            <div
              ref={attachTranscript}
              className="side-chat-transcript flex min-h-0 flex-1 flex-col overflow-y-auto px-3 py-4"
              style={
                transcriptTopInset && !presentation?.header
                  ? { paddingTop: `calc(1rem + ${transcriptTopInset})` }
                  : undefined
              }
              onScroll={(event) => {
                const node = event.currentTarget;
                followTail.current = node.scrollHeight - node.scrollTop - node.clientHeight < 64;
              }}
            >
              {fullSession && state.loadingMoreHistory && <HistoryLoadingIndicator />}
              {loadFailed ? (
                <div className="flex flex-1 flex-col items-center justify-center gap-2 px-6 text-center">
                  <TriangleAlertIcon className="size-6 text-muted-foreground" />
                  <p className="text-ui font-medium text-foreground">
                    {fullSession ? "Couldn’t load this session" : "Couldn’t load this side chat"}
                  </p>
                  <p className="max-w-[36ch] text-sm text-muted-foreground">
                    {conversationLoadError?.message ?? "Please try again."}
                  </p>
                  <Button
                    type="button"
                    size="sm"
                    variant="outline"
                    className="mt-1"
                    onClick={() => void ensureConversationStreamed(childId)}
                  >
                    Retry
                  </Button>
                </div>
              ) : fullSession && loadingConversation && bubbles.length === 0 ? (
                <p role="status" className="m-auto text-sm text-muted-foreground">
                  Loading session…
                </p>
              ) : isEmpty && launch !== null ? (
                <RunnerStartingIndicator variant="hero" status={launch} />
              ) : isEmpty && presentation?.header ? (
                <div className="flex-1" />
              ) : isEmpty ? (
                <div className="flex flex-1 flex-col items-center justify-center gap-2 px-6 text-center">
                  <MessagesSquareIcon className="size-6 text-muted-foreground" />
                  <p className="text-ui font-medium text-foreground">
                    {fullSession ? "No messages yet" : "Side chat"}
                  </p>
                  {!fullSession && (
                    <p className="max-w-[36ch] text-sm text-muted-foreground">{EMPTY_STATE_BODY}</p>
                  )}
                </div>
              ) : (
                <div ref={listRef} className={cn("flex flex-col gap-4", columnClassName)}>
                  <EditSentMessageContext.Provider
                    value={readOnly || starting ? null : editSentMessage}
                  >
                    {rows.map((bubble, index) => (
                      <BubbleView
                        key={bubbleKey(bubble)}
                        bubble={bubble}
                        isLastAssistant={index === lastAssistantIndex}
                        showsWorking={showsWorking}
                        recoveryDisabled={readOnly}
                      />
                    ))}
                  </EditSentMessageContext.Provider>
                  <WorkingIndicatorRow key={childId} show={showsWorkingRow} />
                  {!fullSession && !readOnly && !showsWorking && (
                    <SendToMainButton childId={childId} bubble={rows[lastAssistantIndex]} />
                  )}
                  {!showsWorkingRow && launch !== null && (
                    <RunnerStartingIndicator variant="row" status={launch} />
                  )}
                  <div ref={bottomRef} />
                </div>
              )}
            </div>
            {fullSession && (
              <>
                <ConversationHistoryAutoLoader
                  key={`history:${childId}`}
                  scrollElement={transcriptElement}
                  rowCount={bubbles.length}
                  onLoad={stopFollowing}
                />
                <JumpToTopButton
                  key={`jump:${childId}`}
                  containerEl={transcriptContainer}
                  scroller={scroller}
                  hasMoreHistory={state.hasMoreHistory}
                  topOffset={
                    transcriptTopInset && !presentation?.header
                      ? `calc(0.5rem + ${transcriptTopInset})`
                      : "0.5rem"
                  }
                />
              </>
            )}
          </div>
          {launch !== null && (
            // A full session's composer is hidden when read-only, so the banner keeps its own gap.
            <SandboxActionBanner
              conversationId={childId}
              className={cn("mx-3 shrink-0", readOnly && "mb-3")}
            />
          )}
          {!readOnly && !starting && (
            <SelectionPopup
              containerRef={transcriptRef}
              onReply={(text) => {
                useChatStore.getState().updateSideChatComposer(composerKey, (current) => ({
                  ...current,
                  ...appendReplyQuote(current, text),
                }));
              }}
            />
          )}
          {readOnly && !pending && (
            <SideChatCommandsPublisher
              childId={childId}
              harness={sessionHarness}
              session={session}
              fullSession={fullSession}
            />
          )}
          {(!fullSession || !readOnly) && (
            <div
              className={cn(
                "shrink-0 px-3 pt-3",
                evenComposerPadding ? "pb-3" : "pb-5",
                columnClassName,
              )}
            >
              {readOnly ? (
                <p className="rounded-md border border-border bg-muted/40 px-3 py-2 text-center text-sm text-muted-foreground">
                  This side chat has ended and can’t be continued.
                </p>
              ) : (
                <SideChatComposer
                  paneRef={paneRef}
                  fullSession={fullSession}
                  childId={childId}
                  harness={sessionHarness}
                  pendingHarness={pendingHarness}
                  session={session}
                  settingsSession={pending ? draftSource : session}
                  agentId={boundAgentId}
                  responseId={activeResponse?.responseId}
                  interruptReady={interruptReady}
                  busy={showsWorking}
                  pending={pending}
                  starting={starting}
                  onStart={onStart ? startSideChat : undefined}
                  onSend={followSentMessage}
                  gridComposer={gridComposer}
                />
              )}
            </div>
          )}
        </div>
      </AssistantPresentationContext.Provider>
    </ConversationScopeContext.Provider>
  );
}

/**
 * The side chat's own context ring, shown only when its usage differs from the
 * main chat's ring beside it (a fresh fork shares the parent's context).
 */
function SideChatContextRing({ childId }: { childId: string }) {
  const { contextWindow, tokensUsed } = useConversationEntryState(childId);
  const mainUsedPercent = useChatStore((s) => contextUsedPercent(s.contextWindow, s.tokensUsed));
  const usedPercent = contextUsedPercent(contextWindow, tokensUsed);
  if (usedPercent === null || usedPercent === mainUsedPercent) return null;
  return (
    <ComposerContextRing contextWindow={contextWindow} tokensUsed={tokensUsed} className="mx-1" />
  );
}

interface SideChatCommandCatalogOptions {
  childId: string;
  harness: string | null | undefined;
  session: Session | null | undefined;
  fullSession: boolean;
  pending: boolean;
  enabled: boolean;
  starting: boolean;
}

/** The commands and skills a side chat offers, for its composer and its sent bubbles. */
function useSideChatCommandCatalog({
  childId,
  harness,
  session,
  fullSession,
  pending,
  enabled,
  starting,
}: SideChatCommandCatalogOptions) {
  const nativeSession = isNativeTerminalSession({ harness, labels: session?.labels });
  // A generic side chat has no host/workspace of its own: it forks the parent and
  // runs in the parent's workspace. Discover skills against the parent (the same
  // catalog the main composer shows); the hostless child always reads unavailable.
  const parentId = fullSession
    ? childId
    : nativeSession
      ? null
      : parentIdFromLabels(session?.labels);
  const { session: parentSession, isLoading: parentLoading } = useSession(parentId);
  const {
    skills,
    skillsStatus,
    refetch: refreshSkills,
  } = useSkills({
    target:
      !pending && parentId !== null && parentSession?.hostId && parentSession.workspace
        ? {
            sessionId: parentId,
            scope: {
              hostId: parentSession.hostId,
              harness: parentSession.harness,
              workspace: parentSession.workspace,
              agentId: parentSession.agentId,
              subAgentName: parentSession.subAgentName,
            },
          }
        : null,
    enabled,
    // A still-loading parent lookup has no target yet; treat it as discovery in
    // flight so a quickly typed /skill is held, not sent to the agent as plaintext.
    starting: starting || (parentId !== null && parentLoading),
  });
  const skillPrefix = skillInvocationPrefix(harness);
  const sideChatBuiltins = useMemo<Record<string, string>>(() => {
    const builtins: Record<string, string> = {};
    if (!nativeSession) builtins["/help"] = BUILTIN_SLASH_COMMANDS["/help"];
    return builtins;
  }, [nativeSession]);
  // A skill whose command exactly matches a built-in can never run (the built-in
  // wins), so drop it to keep the menu's labels aligned with what submitting runs.
  const routableSkills = useMemo(
    () => skills.filter((skill) => !Object.hasOwn(sideChatBuiltins, `${skillPrefix}${skill.name}`)),
    [skills, skillPrefix, sideChatBuiltins],
  );
  const skillCommands = useMemo(
    () =>
      Object.fromEntries(
        routableSkills.map((skill) => [`${skillPrefix}${skill.name}`, skillMenuDescription(skill)]),
      ),
    [routableSkills, skillPrefix],
  );
  const skillLabels = useMemo(
    () => skillDisplayNames(routableSkills, skillPrefix),
    [routableSkills, skillPrefix],
  );
  const menuCommands = useMemo(
    () => ({ ...sideChatBuiltins, ...skillCommands }),
    [sideChatBuiltins, skillCommands],
  );
  return {
    nativeSession,
    skillsStatus,
    refreshSkills,
    skillPrefix,
    sideChatBuiltins,
    skillCommands,
    skillLabels,
    menuCommands,
  };
}

/**
 * Publishes an ended side chat's catalog while its transcript shows, so its sent commands keep
 * their tint after the composer that published it unmounts.
 */
function SideChatCommandsPublisher({
  childId,
  harness,
  session,
  fullSession,
}: {
  childId: string;
  harness: string | null | undefined;
  session: Session | null | undefined;
  fullSession: boolean;
}) {
  const { menuCommands } = useSideChatCommandCatalog({
    childId,
    harness,
    session,
    fullSession,
    pending: false,
    enabled: true,
    starting: false,
  });
  const menuCommandNames = useMemo(() => Object.keys(menuCommands), [menuCommands]);
  usePublishComposerCommands(
    childId,
    menuCommandNames,
    session ? nativeShellHarness(harness, session.permissionLevel ?? null) : null,
  );
  return null;
}

/**
 * The side chat's composer. On a live tab it sends to the child via
 * `pinnedConversationId` (so turns land on the side thread, not the main one)
 * with the main composer's affordances (attach, dictation). On a pending tab it
 * lets the user draft text and choose settings before `onStart` creates the fork.
 * The draft is kept if creation fails.
 */
function SideChatComposer({
  paneRef,
  fullSession,
  childId,
  harness,
  pendingHarness = null,
  session,
  settingsSession,
  agentId,
  responseId,
  interruptReady,
  busy,
  pending,
  starting,
  onStart,
  onSend,
  gridComposer,
}: {
  /** The side chat around this composer: typing there after a click comes here. */
  paneRef: RefObject<HTMLElement | null>;
  fullSession: boolean;
  childId: string;
  harness: string | null | undefined;
  pendingHarness?: string | null;
  session: Session | null | undefined;
  settingsSession: Session | null | undefined;
  agentId: string | null;
  responseId: string | undefined;
  interruptReady: boolean;
  busy: boolean;
  pending: boolean;
  starting: boolean;
  onStart?: (text: string) => Promise<void>;
  /** Called when a live tab sends or queues a follow-up. */
  onSend: () => void;
  gridComposer?: GridComposerSlots;
}) {
  const send = useChatStore((s) => s.send);
  const sendSlashCommand = useChatStore((s) => s.sendSlashCommand);
  const queryClient = useQueryClient();
  const settingsSaving = useIsMutating({ mutationKey: sideChatSettingsMutationKey(childId) }) > 0;
  const settingsSavePending = () =>
    queryClient.isMutating({ mutationKey: sideChatSettingsMutationKey(childId) }) > 0;
  const clearSideChatDraft = useChatStore((s) => s.clearSideChatDraft);
  // Unsent text + attachments live in the store, keyed by child id, NOT in
  // component state: this pane mounts in the desktop rail or the mobile
  // drawer's portal, so crossing the `md` breakpoint (a phone rotating) moves
  // it between subtrees and unmounts it, and so does switching rail tabs.
  const composerKey = gridComposer !== undefined ? gridCellComposerKey(childId) : childId;
  const composer = useChatStore((s) => s.sideChatComposers[composerKey]);
  const { text, files } = composer ?? EMPTY_SIDE_CHAT_COMPOSER;
  // A grid cell's tags and review comments come from its session's shared draft.
  const gridCell = gridComposer !== undefined;
  const reviewComments = useSessionReviewComments(gridCell ? childId : null);
  const sessionMentions = useSessionMentions(gridCell ? childId : null);
  const updateComposer = useChatStore((s) => s.updateSideChatComposer);
  const clearComposer = useChatStore((s) => s.clearSideChatComposer);
  const enqueueMessage = useChatStore((s) => s.enqueueMessage);
  const maybeFlushQueuedHead = useChatStore((s) => s.maybeFlushQueuedHead);
  const dequeueMessage = useChatStore((s) => s.dequeueMessage);
  const steerMessage = useChatStore((s) => s.steerMessage);
  const steerAllQueuedMessages = useChatStore((s) => s.steerAllQueuedMessages);
  const reorderQueuedMessage = useChatStore((s) => s.reorderQueuedMessage);
  const allQueuedMessages = useChatStore((s) => s.queuedMessages);
  const queuedMessages = useMemo(
    () => allQueuedMessages.filter((message) => message.conversationId === childId),
    [allQueuedMessages, childId],
  );
  const queues = !pending;
  useEffect(() => {
    if (queues && queuedMessages.length > 0 && !settingsSaving) maybeFlushQueuedHead(childId);
  }, [queues, queuedMessages, busy, agentId, childId, maybeFlushQueuedHead, settingsSaving]);
  const info = useServerInfo();
  const attachmentPolicy = info === "loading" ? null : (info.filesystem_attachments ?? null);
  useEffect(() => {
    if (info === "loading") return;
    const current = useChatStore.getState().sideChatComposers[composerKey];
    if (!current) return;
    const { accepted, errors } = validateAttachments(current.files, attachmentPolicy);
    if (errors.length === 0) return;
    updateComposer(composerKey, (draft) => ({ ...draft, files: accepted }));
    errors.forEach((message) => toast.error(message));
  }, [attachmentPolicy, composerKey, info, updateComposer]);
  const { failedSendDraft, restoredSendDraft } = useConversationEntryState(
    fullSession ? childId : null,
  );
  useEffect(() => {
    if (!fullSession || !failedSendDraft) return;
    const current =
      useChatStore.getState().sideChatComposers[composerKey] ?? EMPTY_SIDE_CHAT_COMPOSER;
    const failed = takeFailedSendDraft(
      childId,
      !!(current.text.trim() || current.files.length || current.quotes?.length),
    );
    if (!failed) return;
    const { accepted, errors } = validateAttachments(failed.files, attachmentPolicy);
    errors.forEach((message) => toast.error(message));
    // A grid cell restores its tags as tokens, as its edit-and-resend does.
    const recalled = gridCell ? recallGridDraft(failed.text) : null;
    updateComposer(composerKey, () => ({ text: recalled?.text ?? failed.text, files: accepted }));
    if (recalled) setSessionMentions(childId, recalled.mentions);
    // Track the displayed draft for delivery; filtered files require a fresh send ID.
    const entry = conversationRegistry.peek(childId)!;
    const restored = entry.getState().restoredSendDraft;
    if (restored)
      entry.setState({
        restoredSendDraft: { ...restored, files: accepted, replyDraft: undefined },
        pendingRetryStableId: errors.length > 0 ? null : entry.getState().pendingRetryStableId,
      });
  }, [
    fullSession,
    childId,
    composerKey,
    failedSendDraft,
    updateComposer,
    attachmentPolicy,
    gridCell,
  ]);
  useEffect(() => {
    if (!fullSession || !restoredSendDraft?.delivered) return;
    const entry = conversationRegistry.peek(childId);
    const restored = entry?.getState().restoredSendDraft;
    if (!restored?.delivered || restored.conversationId !== childId) return;
    const current =
      useChatStore.getState().sideChatComposers[composerKey] ?? EMPTY_SIDE_CHAT_COMPOSER;
    entry!.setState({ restoredSendDraft: null });
    if (current.quotes?.length) return;
    // A grid cell shows the restored text with its tags as tokens, as it restored it.
    const shown = gridCell ? { ...restored, text: recallGridDraft(restored.text).text } : restored;
    if (
      restoredSendDraftUnchanged(shown, restored.stableId, current.text, current.files, undefined)
    )
      clearComposer(composerKey);
  }, [fullSession, childId, composerKey, restoredSendDraft, clearComposer, gridCell]);
  const setText = useCallback(
    (next: string) => updateComposer(composerKey, (current) => ({ ...current, text: next })),
    [composerKey, updateComposer],
  );
  const [activeTextId, setActiveTextId] = useState<string | null>(null);
  const editText = useCallback(
    (id: string | null, next: string) =>
      updateComposer(composerKey, (current) =>
        id === null
          ? { ...current, text: next }
          : {
              ...current,
              quotes: current.quotes?.map((quote) =>
                quote.id === id ? { ...quote, before: next } : quote,
              ),
            },
      ),
    [composerKey, updateComposer],
  );
  const setFiles = useCallback(
    (mutate: (current: File[]) => File[]) =>
      updateComposer(composerKey, (current) => ({ ...current, files: mutate(current.files) })),
    [composerKey, updateComposer],
  );
  const [interrupting, setInterrupting] = useState(false);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const tailTextareaRef = useRef<ComposerTextTarget | null>(null);
  // Held as state too, so an engine switch that replaces the input re-binds the highlight mirror.
  const [tailTextareaNode, setTailTextareaNode] = useState<ComposerTextTarget | null>(null);
  const bindTailTextarea = useCallback((element: ComposerTextTarget | null) => {
    tailTextareaRef.current = element;
    setTailTextareaNode(element);
  }, []);
  const textareaRef = useRef<ComposerTextTarget | null>(null);
  const voiceEditsRef = useRef(
    new Map<string | null, { before: string; after: string; quoteIds: Set<string> }>(),
  );
  const reconcileVoiceEdits = useCallback((current: SideChatComposerDraft) => {
    for (const [id, edit] of voiceEditsRef.current) {
      // Appending a quote moves the old tail into that quote's preceding text.
      const targetId =
        id ?? current.quotes?.find((item) => !edit.quoteIds.has(item.id))?.id ?? null;
      const value =
        targetId === null
          ? current.text
          : current.quotes?.find((item) => item.id === targetId)?.before;
      if (value !== edit.after || targetId !== id) voiceEditsRef.current.delete(id);
      if (value === edit.after && targetId !== id) voiceEditsRef.current.set(targetId, edit);
    }
  }, []);
  // Manual edits and merged reply fields relinquish dictation's undo ownership.
  useLayoutEffect(() => {
    reconcileVoiceEdits(composer ?? EMPTY_SIDE_CHAT_COMPOSER);
  }, [composer, reconcileVoiceEdits]);
  const activeText = composer?.quotes?.find((quote) => quote.id === activeTextId)?.before ?? text;
  const setActiveText = useCallback(
    (next: string) => {
      const current =
        useChatStore.getState().sideChatComposers[composerKey] ?? EMPTY_SIDE_CHAT_COMPOSER;
      reconcileVoiceEdits(current);
      const before =
        activeTextId === null
          ? current.text
          : current.quotes?.find((item) => item.id === activeTextId)?.before;
      if (before === undefined) return;
      const previous = voiceEditsRef.current.get(activeTextId);
      voiceEditsRef.current.set(activeTextId, {
        before: previous?.before ?? before,
        after: next,
        quoteIds: previous?.quoteIds ?? new Set(current.quotes?.map((item) => item.id)),
      });
      editText(activeTextId, next);
    },
    [activeTextId, composerKey, editText, reconcileVoiceEdits],
  );
  const dictation = useDictationInsert(activeText, setActiveText, textareaRef);
  const composerEngine = useRequestedComposerEngine();
  // An engine switch replaces every input; keep the active one current even without focus.
  const rebindActiveInput = useCallback((target: ComposerTextTarget) => {
    textareaRef.current = target;
  }, []);

  // This tab's seeded text: on a pending tab the "Ask in side chat" selection
  // to QUOTE, on a live tab the `/side` question to SEND.
  const draft = useChatStore((s) => s.sideChatDrafts[childId]);
  const quote = pending ? draft : undefined;
  const quotes = [
    ...(quote === undefined ? [] : [{ id: "seed", before: "", text: quote }]),
    ...(composer?.quotes ?? []),
  ];
  useAutoGrowTextarea(tailTextareaRef, text, quotes.length ? Infinity : 10);
  const autoSend = pending ? undefined : draft;
  useEffect(() => {
    setActiveTextId(null);
    textareaRef.current = tailTextareaRef.current;
    if (quote !== undefined || composer?.quotes?.length) tailTextareaRef.current?.focus();
  }, [quote, composer?.quotes?.length]);
  // Refresh lifecycle labels after a send or recovery attempt.
  const refreshLabels = useCallback(
    () => void queryClient.invalidateQueries({ queryKey: ["session", childId] }),
    [queryClient, childId],
  );
  // Send the seeded question once the child's agent binding is known. The text
  // stays in the store until this dispatches — never copied into component
  // state first — so unmounting in the meantime (closing the mobile drawer,
  // switching tabs) defers the send instead of discarding the only copy.
  useEffect(() => {
    if (autoSend === undefined || agentId === null || settingsSaving) return;
    // Re-read and consume the LIVE draft rather than the one captured at
    // render: a replayed mount effect (React StrictMode in development) would
    // otherwise send the captured question a second time.
    const question = useChatStore.getState().sideChatDrafts[childId];
    if (question === undefined) return;
    clearSideChatDraft(childId);
    void send(question, agentId, undefined, { pinnedConversationId: childId }).finally(
      refreshLabels,
    );
  }, [autoSend, agentId, send, childId, clearSideChatDraft, refreshLabels, settingsSaving]);

  const ready = (pending ? !starting : agentId !== null) && !settingsSaving;
  // A full session (a grid cell, a project or workflow panel) keeps its own keyboard handling.
  useTypeToComposer(() => tailTextareaRef.current?.focus(), paneRef, {
    enabled: ready && !fullSession,
    whenNothingFocused: false,
  });
  // A tab opened from a "+" is ready to type without a click. A live fork's
  // input stays disabled until the child's agent binding arrives, so wait for it.
  const autoFocus = composer?.autoFocus === true;
  const dropFocusRequest = useCallback(() => {
    // The tab may have been closed or its draft sent meanwhile; don't recreate it.
    if (!useChatStore.getState().sideChatComposers[composerKey]) return;
    updateComposer(composerKey, (current) => ({ ...current, autoFocus: false }));
  }, [composerKey, updateComposer]);
  useEffect(() => {
    if (!autoFocus || !ready) return;
    // The user may already be typing elsewhere, e.g. during a slow fork before
    // this pane mounted; leave that field alone and just drop the request.
    const input = tailTextareaRef.current;
    const active = document.activeElement;
    if (input && composerTargetElement(input) !== active && !isOtherTextInput(active, input)) {
      input.focus();
      // Continue a restored draft from its end, not before its first word.
      input.setSelectionRange(input.value.length, input.value.length);
    }
    dropFocusRequest();
  }, [autoFocus, ready, dropFocusRequest]);
  // Typing elsewhere while the fork binds cancels the request so focus is not
  // pulled away later; a closing menu returning focus to its button does not.
  useEffect(() => {
    if (!autoFocus || ready) return;
    const cancelOnOtherInput = (event: FocusEvent) => {
      if (isOtherTextInput(event.target, tailTextareaRef.current)) dropFocusRequest();
    };
    document.addEventListener("focusin", cancelOnOtherInput);
    return () => document.removeEventListener("focusin", cancelOnOtherInput);
  }, [autoFocus, ready, dropFocusRequest]);
  const canSend =
    !gridComposer?.sendDisabledReason &&
    (serializeReplyDraft({ quotes, text }).trim().length > 0 ||
      (!pending && files.length > 0) ||
      reviewComments.length > 0);
  // The tags and review comments a send carries. A grid cell's come from its session draft.
  const sharedTags = presentTaggedMentions(sessionMentions, [
    text,
    ...quotes.map((replyQuote) => replyQuote.before),
  ]);
  const sendContext: ComposerSendContext = {
    mentions: composerInlineMentions(sharedTags ?? { files: [], sessions: [] }, harness ?? null),
    reviewComments,
  };
  const addFiles = (incoming: File[]) => {
    const { accepted, errors } = validateAttachments(incoming, attachmentPolicy);
    errors.forEach((message) => toast.error(message));
    if (accepted.length) setFiles((current) => [...current, ...accepted]);
  };
  const onPaste = (event: ComposerPasteEvent) => {
    const pasted = clipboardFiles(event.clipboardData);
    if (!pasted.length) {
      insertPastedText(event);
      return;
    }
    event.preventDefault();
    if (!ready) return;
    if (pending) {
      toast.error("Send a text question to start the side chat before attaching files.");
      return;
    }
    addFiles(pasted);
  };
  // Slash suggestions mirror the main composer: the session's skills plus /help.
  // Other built-ins (/model, /compact, …) act on the main session and stay out.
  const isMobile = useIsMobileViewport();
  const [inputFocused, setInputFocused] = useState(false);
  const [commandNotice, setCommandNotice] = useState<string | null>(null);
  useDismissOnEscape(commandNotice !== null, () => setCommandNotice(null));
  // A grid cell's "@" picker: the full-screen composer's menu over the cell's session.
  // Side chats never open it, so their listing queries stay off.
  const fileMentionHarnesses = useFileMentionHarnesses(gridCell);
  const [typedMention, setTypedMention] = useState<MentionState | null>(null);
  // A send or an edit can change the text under an open "@", which then closes its menu.
  const mention =
    typedMention !== null &&
    text.slice(typedMention.start, typedMention.end) === `@${typedMention.query}`
      ? typedMention
      : null;
  const { children: cellChildren } = useChildSessions(gridCell ? childId : null);
  const fileMentionsEnabled =
    gridCell && harnessSupportsFileMentions(harness, fileMentionHarnesses);
  // A cell's root listing waits on the workspace environment, as the all-files query does.
  const environment = useWorkspaceEnvironment(gridCell ? childId : undefined, {
    enabled: fileMentionsEnabled,
  });
  const { mentionDir, mentionFilter, mentionEntries, sessionEntries, mentionListingPending } =
    useMentionListings({
      conversationId: gridCell ? childId : null,
      enabled: fileMentionsEnabled,
      mention,
      subagents: cellChildren,
      environmentLoading: environment.isLoading,
    });
  const {
    mentionIndex,
    mentionOpen,
    sessionMenu,
    attachMention,
    openMentionDir,
    attachSession,
    handleKeyDown: handleMentionKeyDown,
    handleTokenBackspace,
    dismiss: dismissMention,
  } = useMentionBrowser({
    mention,
    setMention: setTypedMention,
    mentionEntries,
    sessionEntries,
    text,
    setText,
    textareaRef,
    isMobile,
    tags: gridCell
      ? {
          mentions: sessionMentions ?? NO_TAGGED_MENTIONS,
          updateMentions: (update) =>
            setSessionMentions(
              childId,
              update(getSessionDraft(childId)?.mentions ?? NO_TAGGED_MENTIONS),
            ),
        }
      : undefined,
  });
  const mentionMenuOpen = mentionOpen || mentionListingPending;
  const {
    nativeSession,
    skillsStatus,
    refreshSkills,
    skillPrefix,
    sideChatBuiltins,
    skillCommands,
    skillLabels,
    menuCommands,
  } = useSideChatCommandCatalog({
    childId,
    harness,
    session,
    fullSession,
    pending,
    enabled: !pending && ready,
    starting,
  });
  // /help lists what this side chat offers; shown locally, never sent as a turn.
  const showHelp = useCallback(() => {
    const lines = Object.entries(menuCommands).map(([name, desc]) => `${name} — ${desc}`);
    setCommandNotice(lines.join("\n"));
  }, [menuCommands]);
  // Tab fills the draft with the chosen command; Enter or click runs a built-in.
  const completeMenuSelection = (cmd: string) => {
    setText(slashCompletion.complete(cmd).text);
  };
  // Insert a chosen skill at the caret; a built-in runs immediately (no args).
  const applyMenuSelection = (cmd: string) => {
    if (Object.hasOwn(sideChatBuiltins, cmd)) {
      setText("");
      if (cmd === "/help") showHelp();
      return;
    }
    completeMenuSelection(cmd);
  };
  const slashCompletion = useSlashCompletion({
    text,
    commands: menuCommands,
    skills: skillCommands,
    labels: skillLabels,
    textareaRef,
    prefix: skillPrefix,
    status: skillsStatus,
    mobile: isMobile,
    mobileEnterCompletes: false,
    escapeClearsOnlyWithContent: true,
    // A pending tab has no session yet; a native TUI reads slash text itself. Enter must
    // not pick a built-in from the menu when the send carries context.
    allowOpen:
      inputFocused &&
      !pending &&
      !nativeSession &&
      !mentionMenuOpen &&
      !carriesMessageContext({ quotes, text }, files, sendContext),
    onSelect: applyMenuSelection,
    onTabComplete: completeMenuSelection,
    clearText: () => setText(""),
  });
  const menuCommandNames = useMemo(() => Object.keys(menuCommands), [menuCommands]);
  // Codex forks from a `/side` message, so its pending text never reaches the shell; other
  // forks send it as the child's first message. Only the root's owner starts a side chat.
  // A live tab's null level means owner, so wait for the snapshot before codex's owner-only `!`.
  const nativeShell = pending
    ? usesNativeSideChatFork(pendingHarness)
      ? null
      : nativeShellHarness(pendingHarness, LEVEL_OWNER)
    : session
      ? nativeShellHarness(harness, session.permissionLevel ?? null)
      : null;
  const outgoingText = isSlashCommandText(text) ? text.trim() : text.trimEnd();
  const highlight = useComposerHighlight({
    value: text,
    commandNames: menuCommandNames,
    enabled: quotes.length === 0 && files.length === 0,
    // Files go out as separate blocks, so the message is no longer a lone `!` text.
    shellEnabled: files.length === 0,
    nativeShell,
    refusedNativeShell:
      pending || !session ? null : ownerOnlyShellHarness(harness, session.permissionLevel ?? null),
    // Classify what is sent: trimmed, and in a grid cell with review comments appended.
    classifyValue: gridCell
      ? buildOutgoingMessage({ quotes, text }, outgoingText, sendContext).text
      : serializeReplyDraft({ quotes, text: outgoingText }),
    // Tagged mentions aren't painted as pills here.
    mentionTokens: [],
    textareaRef: tailTextareaRef,
    textareaNode: tailTextareaNode,
    sendContext: { ...sendContext, quotes },
  });
  usePublishComposerCommands(childId, menuCommandNames, nativeShell);
  // Like the main composer, a draft turns Interrupt into Send.
  const showInterrupt = !pending && busy && !canSend;

  const interruptSideChat = () => {
    if (interrupting || !interruptReady) return;
    setInterrupting(true);
    void interrupt(childId, responseId)
      .catch(() => toast.error("Couldn’t interrupt this side chat. Please try again."))
      .finally(() => setInterrupting(false));
  };

  const submit = ({ queue = false }: ComposerSendOptions = {}) => {
    if (settingsSavePending()) return;
    const trimmed = outgoingText;
    const refused = () => {
      if (highlight.refusal === null) return false;
      setCommandNotice(highlight.refusal);
      return true;
    };
    if (pending) {
      if (!canSend || starting || !onStart || refused()) return;
      // Keep the text so a failed fork can be retried without re-typing.
      void onStart(serializeReplyDraft({ quotes, text: trimmed }));
      return;
    }
    if (!canSend || agentId === null || refused()) return;
    // On in-process harnesses /help and skills resolve locally; native TUIs
    // (claude-native, codex-native) read the text themselves, and a quote, attachment,
    // tag or review comment is always an ordinary message.
    const routeLocally =
      !nativeSession && !carriesMessageContext({ quotes, text }, files, sendContext);
    // A lone command token with skill discovery in flight has nothing to run
    // yet; only hold when the submission would route locally.
    if (routeLocally && slashCompletion.pendingCompletion) return;
    const builtin = routeLocally
      ? matchSlashCommandInvocation(trimmed, Object.keys(sideChatBuiltins))
      : null;
    const skill = routeLocally
      ? matchSlashCommandInvocation(trimmed, Object.keys(skillCommands))
      : null;
    const runSkill = (match: { command: string; args: string }) => {
      clearComposer(composerKey);
      onSend();
      void sendSlashCommand(match.command.slice(1), match.args, agentId, {
        pinnedConversationId: childId,
      }).finally(refreshLabels);
    };
    // A multi-word catalog skill outranks a built-in that matches only its first
    // word ("/help desk ..." runs the skill); an exact-name collision keeps
    // built-in precedence.
    if (skill !== null && skill.command !== trimmed.split(/\s+/)[0]) {
      runSkill(skill);
      return;
    }
    if (builtin !== null) {
      setText("");
      if (builtin.command === "/help") showHelp();
      return;
    }
    if (skill !== null) {
      runSkill(skill);
      return;
    }
    const outgoing = files.length > 0 ? files : undefined;
    // A grid cell sends what the full-screen composer sends: tags expanded, review comments kept.
    const composed = gridCell
      ? buildOutgoingMessage({ quotes, text }, trimmed, sendContext)
      : { text: serializeReplyDraft({ quotes, text: trimmed }), replyDraft: undefined };
    const message = composed.text;
    const child = conversationRegistry.peek(childId)?.getState();
    if (
      queues &&
      child !== undefined &&
      shouldQueueSend(
        childId,
        child.status,
        child.sessionStatus,
        useChatStore.getState().queuedMessages,
        readAlwaysSteer() && !queue,
        // A codex /side command posts now even mid-turn, as the full-screen composer does.
        gridCell && usesNativeSideChatFork(harness) && isSideChatCommand(message.trim()),
        holdsInitialDraft(child),
      )
    ) {
      clearComposer(composerKey);
      if (gridCell) clearLocalReviewContexts(childId);
      onSend();
      enqueueMessage(
        message,
        outgoing,
        gridCell ? composed.replyDraft : snapshotReplyDraft({ quotes, text: trimmed }),
        childId,
        { drainInStore: true },
      );
      return;
    }
    // A running Codex chat refuses a steered /compact; keep the draft as the main composer does.
    if (isCompactControl(harness, message, outgoing) && rejectBusyCompact(childId)) return;
    clearComposer(composerKey);
    if (gridCell) clearLocalReviewContexts(childId);
    onSend();
    void send(message, agentId, outgoing, {
      pinnedConversationId: childId,
      ...(composed.replyDraft ? { replyDraft: composed.replyDraft } : {}),
    }).finally(refreshLabels);
  };

  const handleKeyDown = (event: ComposerKeyboardEvent, intent: ComposerKeyIntent) => {
    // Mod+Enter inverts Always steer mid-turn: with it on, the draft waits in the queue
    // for the turn to end; otherwise it submits any draft, then steers the whole queue.
    if (queues && intent.shouldSteerAllFromKeyboard) {
      event.preventDefault();
      // An open "@" menu keeps its draft unsent, so the queue waits with it.
      if (settingsSavePending() || mentionMenuOpen) return;
      if (canSend && busy && readAlwaysSteer()) {
        submit({ queue: true });
        return;
      }
      submit();
      steerAllQueuedMessages(childId);
      return;
    }
    // An open "@" menu takes its keys first; Shift+Tab stays with the permission cycle.
    if (!isPermissionModeCycleKey(event) && handleMentionKeyDown(event)) return;
    // Only the tail input's text holds tags, so only it removes a whole token.
    if (event.currentTarget === tailTextareaRef.current && handleTokenBackspace(event)) return;
    if (slashCompletion.handleKey(event, intent)) return;
    // Only a grid cell has a permission chip; a side chat leaves Shift+Tab to the browser.
    if (isPermissionModeCycleKey(event) && gridComposer?.cyclePermissionMode?.()) {
      event.preventDefault();
      return;
    }
    // Esc closes slash-command output before it can reach the turn.
    if (event.key === "Escape" && commandNotice !== null) {
      event.preventDefault();
      setCommandNotice(null);
      return;
    }
    // A grid pane is a whole session, so only side chats let Escape stop the turn.
    if (event.key === "Escape" && queues && !fullSession && busy) {
      event.preventDefault();
      interruptSideChat();
      return;
    }
    if (intent.shouldSubmitFromKeyboard) {
      event.preventDefault();
      // Enter with the "@" menu open picks from it or waits for its listing; it never sends.
      if (mentionMenuOpen) return;
      submit();
    }
  };
  const focusText = (id: string | null, input: ComposerTextTarget) => {
    setActiveTextId(id);
    textareaRef.current = input;
    dictation.noteFocus();
  };

  return (
    <>
      {!pending && (
        <input
          ref={fileInputRef}
          type="file"
          multiple
          accept={attachmentAccept(attachmentPolicy)}
          className="hidden"
          onChange={(event) => {
            if (event.target.files) {
              addFiles(Array.from(event.target.files));
              event.target.value = "";
            }
          }}
        />
      )}
      {commandNotice !== null && (
        <ComposerFeedbackRow data-testid="side-chat-command-notice" data-escape-owner="">
          {commandNotice}
        </ComposerFeedbackRow>
      )}
      {/* Its design tool requests still on their way (none yet for a chat not started). */}
      {!pending && <DesignOutboxStrip conversationId={childId} widthClassName="mx-3 w-auto" />}
      {queues && (
        <TooltipProvider>
          <QueuedMessagesStrip
            messages={queuedMessages}
            onDelete={dequeueMessage}
            onEdit={(queueId) => {
              const target = queuedMessages.find((message) => message.queueId === queueId);
              if (!target) return;
              if (gridCell) {
                const recalled = recallGridQueuedDraft(target);
                updateComposer(composerKey, () => ({
                  ...recalled.draft,
                  files: target.files ?? [],
                }));
                setSessionMentions(childId, recalled.mentions);
              } else {
                const restored = restoreReplyDraft(target.text, target.replyDraft);
                updateComposer(composerKey, () => ({ ...restored, files: target.files ?? [] }));
              }
              dequeueMessage(queueId);
              tailTextareaRef.current?.focus();
            }}
            onSteer={
              settingsSaving
                ? undefined
                : (queueId) => {
                    if (!settingsSavePending()) steerMessage(queueId);
                  }
            }
            onReorder={reorderQueuedMessage}
            widthClassName="mx-3 w-auto"
          />
        </TooltipProvider>
      )}
      {gridComposer?.workspace}
      <ChatComposer
        engine={composerEngine}
        dictating={dictation.hasInterim}
        draftKey={childId}
        activeInputId={activeTextId ?? COMPOSER_TAIL_INPUT_ID}
        onActiveInputChange={rebindActiveInput}
        hasContent={!pending && files.length > 0}
        data-side-chat="true"
        keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
        className={highlight.cardClassName}
        input={{
          ref: bindTailTextarea,
          value: text,
          onChange: (event) => {
            if (commandNotice !== null) setCommandNotice(null);
            slashCompletion.onSelectionChange(event.currentTarget);
            setText(event.currentTarget.value);
            if (gridCell)
              setTypedMention(
                detectMentionAt(
                  event.currentTarget.value,
                  event.currentTarget.selectionStart ?? event.currentTarget.value.length,
                  sessionEntries.map((row) => row.title),
                ),
              );
          },
          onSelect: (event) => slashCompletion.onSelectionChange(event.currentTarget),
          onFocus: (event) => {
            setInputFocused(true);
            focusText(null, event.currentTarget);
          },
          // Menu rows preventDefault on mousedown so selecting one keeps focus.
          onBlur: () => {
            setInputFocused(false);
            dismissMention();
          },
          placeholder:
            gridComposer?.sendDisabledReason ??
            gridComposer?.placeholder ??
            (fullSession ? "Reply to this session..." : "Ask a side question..."),
          "aria-label": fullSession ? "Message the agent" : "Ask a side question",
          rows: gridComposer ? 1 : undefined,
          heightMode: quotes.length ? "unbounded" : "compact",
          disabled: !ready,
          "data-testid": "side-chat-input",
          onKeyDown: handleKeyDown,
          onPaste,
          ...highlight.input,
          className: cn(quotes.length && "max-h-none overflow-y-hidden", highlight.input.className),
        }}
        slots={{
          beforeInput: slashCompletion.open ? (
            <SlashCommandMenu
              query={slashCompletion.query}
              activeIndex={slashCompletion.index}
              onSelect={applyMenuSelection}
              commands={slashCompletion.commands}
              builtinNames={slashCompletion.builtinNames}
              labels={slashCompletion.labels}
              skillsStatus={skillsStatus}
              onRetrySkills={() => void refreshSkills()}
            />
          ) : mentionMenuOpen ? (
            <FileMentionMenu
              currentDir={mentionDir}
              query={mention?.query ?? ""}
              fileQuery={mentionFilter}
              activeIndex={mentionIndex}
              entries={mentionEntries}
              loading={mentionListingPending}
              onOpenDir={openMentionDir}
              onAttach={attachMention}
              sessionMenu={sessionMenu}
              onAttachSession={attachSession}
            />
          ) : undefined,
          inputPrefix:
            quotes.length === 0 ? undefined : (
              <ReplyDraftBlocks
                quotes={quotes}
                activeTextId={activeTextId}
                keyboard={{ submitWithModEnter: false, preventsKeyboardSubmit: false }}
                disabled={!ready}
                inputFor={(replyQuote) => ({
                  onChange: (event) => editText(replyQuote.id, event.currentTarget.value),
                  onFocus: (event) => focusText(replyQuote.id, event.currentTarget),
                  onKeyDown: handleKeyDown,
                  onPaste,
                })}
                onRemove={(id) => {
                  if (id === "seed") clearSideChatDraft(childId);
                  else
                    updateComposer(composerKey, (current) => ({
                      ...current,
                      ...removeReplyQuote({ ...current, quotes: current.quotes ?? [] }, id),
                    }));
                }}
              />
            ),
          inputBackdrop: highlight.backdrop,
          inputHint: highlight.hint,
          attachments:
            (!pending && files.length > 0) || reviewComments.length > 0 ? (
              <>
                {!pending && files.length > 0 && (
                  <ComposerAttachments
                    files={files}
                    onRemove={(index) => setFiles((prev) => prev.filter((_, i) => i !== index))}
                  />
                )}
                <ComposerLocalReviewChips comments={reviewComments} />
              </>
            ) : undefined,
        }}
        actions={{
          leading: pending ? null : (
            <>
              <ComposerAddMenu
                disabled={agentId === null}
                onAttach={() => fileInputRef.current?.click()}
                showGoal={false}
                showPlan={false}
                planActive={false}
                testIdPrefix="side-chat"
              />
              {gridComposer?.leading}
            </>
          ),
          trailing: (
            <>
              {!fullSession && !pending && <SideChatContextRing childId={childId} />}
              {!fullSession && settingsSession?.id && (
                <SideChatSettings
                  key={childId}
                  session={settingsSession}
                  draft={
                    pending
                      ? {
                          settings: composer?.settings,
                          disabled: starting,
                          onChange: (updates) =>
                            updateComposer(composerKey, (current) => ({
                              ...current,
                              settings: { ...current.settings, ...updates },
                            })),
                        }
                      : undefined
                  }
                />
              )}
              {gridComposer?.trailing}
              <ComposerMicButton
                className="size-8 md:size-7"
                disabled={!ready}
                onVoiceStart={() => voiceEditsRef.current.clear()}
                onVoiceDiscard={() => {
                  reconcileVoiceEdits(
                    useChatStore.getState().sideChatComposers[composerKey] ??
                      EMPTY_SIDE_CHAT_COMPOSER,
                  );
                  const edits = [...voiceEditsRef.current];
                  voiceEditsRef.current.clear();
                  for (const [id, edit] of edits) editText(id, edit.before);
                }}
                inputRef={textareaRef}
                onTranscript={(spoken) => dictation.appendFinal(spoken)}
                onInterim={(spoken) => dictation.replaceInterim(spoken)}
              />
              <ComposerSendButton
                type="button"
                label={
                  fullSession
                    ? showInterrupt
                      ? "Interrupt session"
                      : "Send message"
                    : showInterrupt
                      ? "Interrupt side chat"
                      : "Send side question"
                }
                interrupt={showInterrupt}
                busy={showInterrupt && interrupting}
                disabled={showInterrupt ? interrupting || !interruptReady : !canSend || !ready}
                onClick={showInterrupt ? interruptSideChat : () => submit()}
                data-testid={showInterrupt ? "side-chat-interrupt" : "side-chat-send"}
              />
            </>
          ),
        }}
      />
    </>
  );
}

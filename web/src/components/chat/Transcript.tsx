import { FactoryTicketLinksProvider } from "@/components/blocks/FactoryTicketLink";
import {
  memo,
  startTransition,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useReducer,
  useRef,
  useState,
} from "react";
import { createPortal, flushSync } from "react-dom";
import { elementScroll, measureElement, useVirtualizer } from "@tanstack/react-virtual";
import { DisplayedTranscriptContext } from "@/components/chat/displayedTranscript";
import { useStickToBottomContext } from "use-stick-to-bottom";
import {
  Conversation,
  ConversationContent,
  ConversationEmptyState,
  ConversationScrollButton,
} from "@/components/ai-elements/conversation";
import { Message, MessageContent } from "@/components/ai-elements/message";
import { ElicitationCard } from "@/components/blocks/ApprovalCard";
import { TaskMarkersProvider } from "@/components/blocks/TaskActivityMessage";
import { readTaskActivity, taskMarkerId } from "@/lib/taskActivity";
import { cn } from "@/lib/utils";
import { getCurrentAuthorId } from "@/lib/identity";
import { hasCommandModifier } from "@/lib/hotkeys";
import { isSystemUserContent, parseSystemMessage } from "@/lib/systemMessage";
import { isTerminalCommandInput, isTextBlock, orderedTranscriptItemIds } from "@/lib/blocks";
import {
  type Bubble,
  type BubbleCache,
  buildBubbles,
  createBubbleCache,
  liveCandidateAssistantIndex,
} from "@/lib/renderItems";
import { launchNoteBubble, sendableQueuedHead, useChatStore } from "@/store/chatStore";
import { hasCommittedUserMessage, shownLaunchNote, useLaunchNoteFor } from "@/store/launchNotes";
import { TranscriptScrollbar } from "@/pages/TranscriptScrollbar";
import { TurnRail, type Turn } from "@/pages/TurnRail";
import { FloatingBannerStack, StreamBudgetBanner } from "@/components/StreamBudgetBanner";
import { useSessionTasks } from "@/hooks/useSessionTasks";
import { FactorySessionIdentity } from "@/projectHome/FactorySessionIdentity";
import {
  FactoryCardPinsProvider,
  PinnedFactoryCards,
  useFactoryCardPins,
} from "@/components/blocks/FactoryCardPins";
import { showsUncommittedBelowReply } from "@/lib/factoryCardPins";
import { useSearchParams } from "@/lib/routing";
import { MESSAGE_QUERY_PARAM } from "@/lib/messageDeepLink";
import { onFindOpened } from "@/lib/nativeBridge";
import { useMessageDeepLink } from "@/hooks/useMessageDeepLink";
import { useMessageNavHotkeys } from "@/hooks/useMessageNavHotkeys";
import { useUserMessageNav } from "@/hooks/useUserMessageNav";
import { useQuickPickPaletteEnabled } from "@/shell/screenCommands/useQuickPickPaletteCommands";
import { ChatTasksPreview, hasTaskPreview } from "@/shell/ChatTasksPreview";
import { setChatPaneTasksShown, useChatPaneTasksHost } from "@/shell/chatPaneToolbarHost";
import { useTranscriptBanners } from "@/shell/extensionSlots";
import {
  RunnerStartingIndicator,
  McpStartupIndicator,
  SandboxActionBanner,
} from "@/pages/ChatIndicators";
import { CHAT_COLUMN_WIDTH } from "@/pages/chatLayout";
import {
  type ConversationScroller,
  BubbleView,
  ConversationScrollRefBridge,
  HistoryAutoLoader,
  HistoryLoadingIndicator,
  JumpToTopButton,
  KeepBottomOnResize,
  LatestTurnSpacer,
  ScrollToBottomOnSend,
  WorkingIndicatorRow,
  isEmptyAssistantBubble,
  replyHandoff,
  bubbleKey,
  collectPendingElicitations,
  computeIsWorking,
  extractUserText,
  isSystemBubble,
  reorderCommittedRequestElicitations,
  shouldShowWorkingIndicator,
  stripGatedSubagentRoutingChips,
  stripPendingElicitations,
  userMessageOrigin,
  buildRateLimitedBubbles,
  withUncommittedUserBubbles,
} from "@/components/chat/chatBubbleParts";
import { TranscriptPaletteCommands } from "@/components/chat/TranscriptPaletteCommands";
import { usePeerSessionMessageDisplay } from "@/lib/peerSessionMessagePreferences";
import { SCROLL_RESTORE_BUDGET_MS } from "@/shell/useScrollRestore";

export interface TranscriptProps {
  /** Ref callback for the conversation wrapper element (SelectionPopup scope +
   *  JumpToTopButton hover ancestor). Owned by the parent, forwarded here. */
  setConversationEl: (el: HTMLDivElement | null) => void;
  /** Wrapper element the JumpToTopButton attaches its hover listeners to. */
  containerEl: HTMLElement | null;
  /** StickToBottom scroll container + lock controls, lifted by the bridge. */
  scroller: ConversationScroller | null;
  setScroller: (s: ConversationScroller | null) => void;
  /** Bumped on each local send so the list scrolls back to the bottom. */
  sendScrollNonce: number;
  hasMoreHistory: boolean;
  loadingMoreHistory: boolean;
  isMobileViewport: boolean;
  /** Display-only "Working…" gate (edge-driven, from the parent). */
  showsWorking: boolean;
  agentsError: unknown;
  canGreetOwner?: boolean;
  /** True while a managed-sandbox launch is in flight (cold-launch spinner). */
  sandboxLaunching: boolean;
  /** Pub/sub ref for the LatestTurnSpacer's synchronous re-measure handle. */
  spacerMeasureRef: React.RefObject<(() => void) | null>;
  /** Hides approval verdict actions on pending elicitations (read-only sessions). */
  readOnly?: boolean;
}

function isHiddenSubagentWakeBubble(bubble: Bubble): boolean {
  if (bubble.kind !== "user") return false;
  const first = bubble.content[0];
  if (!first || !isTextBlock(first) || !first.text.startsWith("[System: sub-agent ")) return false;
  if (!bubble.content.every(isTextBlock)) return false;
  const parsed = parseSystemMessage(extractUserText(bubble.content));
  return parsed?.kind === "subagent_wake" && parsed.body === "";
}

/** Whether *bubble* holds the task marker *markerId*, as a notice of its own or beside its work. */
function bubbleHasMarker(bubble: Bubble, markerId: string): boolean {
  const matches = (data: Record<string, unknown>) => {
    const activity = readTaskActivity(data);
    return activity !== null && taskMarkerId(activity) === markerId;
  };
  if (bubble.kind === "subagent_activity") return matches(bubble.data);
  if (bubble.kind !== "assistant") return false;
  return bubble.items.some((item) => item.kind === "subagent_activity" && matches(item.data));
}

function isSessionMessageBubble(bubble: Bubble): boolean {
  return bubble.kind === "user" && userMessageOrigin(bubble.content) !== null;
}

function isUserTurnBubble(
  bubble: Bubble,
  hideSessionMessages: boolean,
): bubble is Extract<Bubble, { kind: "user" }> {
  return (
    bubble.kind === "user" &&
    !isSystemBubble(bubble) &&
    !(hideSessionMessages && isSessionMessageBubble(bubble))
  );
}

function* transcriptTurnChunks(
  bubbles: readonly Bubble[],
  previous: readonly Turn[],
  hideSessionMessages: boolean,
  timeExpired: () => boolean,
): Generator<void, readonly Turn[]> {
  let out: Turn[] | null = null;
  let turnIndex = 0;
  let user: Extract<Bubble, { kind: "user" }> | null = null;
  let preview = "";
  const finishTurn = () => {
    if (!user) return;
    const userText = extractUserText(user.content);
    const responsePreview = preview.slice(0, 240);
    const previousTurn = previous[turnIndex];
    if (
      previousTurn?.itemId === user.itemId &&
      previousTurn.userText === userText &&
      previousTurn.responsePreview === responsePreview
    ) {
      out?.push(previousTurn);
    } else {
      out ??= previous.slice(0, turnIndex);
      out.push({ itemId: user.itemId, userText, responsePreview });
    }
    turnIndex++;
  };
  for (let index = 0; index < bubbles.length; index++) {
    // Yield even in a long run without user turns or assistant text.
    if (index > 0 && (index % 100 === 0 || (index % 16 === 0 && timeExpired()))) yield;
    const bubble = bubbles[index]!;
    if (isUserTurnBubble(bubble, hideSessionMessages)) {
      finishTurn();
      user = bubble;
      preview = "";
    } else if (user && !preview && bubble.kind === "assistant") {
      const textItem = bubble.items.find((item) => item.kind === "text" && item.text.trim());
      if (textItem && textItem.kind === "text") preview = textItem.text.trim();
    }
  }
  finishTurn();
  return out ?? (turnIndex === previous.length ? previous : previous.slice(0, turnIndex));
}

/** One rail tick per user turn, reusing records and the array when their previews match. */
export function buildTranscriptTurns(
  bubbles: readonly Bubble[],
  previous: readonly Turn[] = [],
  hideSessionMessages = false,
): readonly Turn[] {
  const chunks = transcriptTurnChunks(bubbles, previous, hideSessionMessages, () => false);
  for (;;) {
    const result = chunks.next();
    if (result.done) return result.value;
  }
}

/**
 * Keep model-facing sub-agent wake messages out of the visible row geometry.
 *
 * :param hideSessionMessages: Also drop messages other sessions sent, when the
 *     reader chose to hide them.
 */
export function visibleTranscriptBubbles(bubbles: Bubble[], hideSessionMessages = false): Bubble[] {
  let visible: Bubble[] | null = null;
  for (let index = 0; index < bubbles.length; index += 1) {
    const bubble = bubbles[index]!;
    if (
      isEmptyAssistantBubble(bubble) ||
      isHiddenSubagentWakeBubble(bubble) ||
      (hideSessionMessages && isSessionMessageBubble(bubble))
    ) {
      visible ??= bubbles.slice(0, index);
    } else {
      visible?.push(bubble);
    }
  }
  return visible ?? bubbles;
}

export function isNativeFindShortcut(
  event: Pick<
    globalThis.KeyboardEvent,
    "altKey" | "ctrlKey" | "defaultPrevented" | "key" | "metaKey"
  >,
): boolean {
  return (
    !event.defaultPrevented &&
    !event.altKey &&
    event.key.toLowerCase() === "f" &&
    (event.metaKey || event.ctrlKey)
  );
}

/**
 * The scrolling transcript column: the ONLY subtree that subscribes to the
 * streaming-hot store fields (`blocks`, `activeResponse`, `pendingUserMessages`,
 * `interruptedResponseIds`, `sessionStatus`) and rebuilds the bubble list. It's
 * wrapped in `memo` and receives only edge-driven / stable props, so a streaming
 * frame re-renders this subtree alone — the composer, header, status bar, and
 * dialogs bail out via React's normal prop-equality check.
 */
function TranscriptImpl({
  setConversationEl,
  containerEl,
  scroller,
  setScroller,
  sendScrollNonce,
  hasMoreHistory,
  loadingMoreHistory,
  isMobileViewport,
  showsWorking,
  agentsError,
  canGreetOwner,
  sandboxLaunching,
  spacerMeasureRef,
  readOnly = false,
}: TranscriptProps) {
  const blocks = useChatStore((s) => s.blocks);
  const loadedItemIds = useChatStore((s) => s.loadedItemIds);
  const pendingUserMessages = useChatStore((s) => s.pendingUserMessages);
  const failedUploads = useChatStore((s) => s.failedUploads);
  const failedInputs = useChatStore((s) => s.failedInputs);
  const queuedMessages = useChatStore((s) => s.queuedMessages);
  const steerMessage = useChatStore((s) => s.steerMessage);
  const dequeueMessage = useChatStore((s) => s.dequeueMessage);
  const activeResponse = useChatStore((s) => s.activeResponse);
  const interruptedResponseIds = useChatStore((s) => s.interruptedResponseIds);
  const sessionStatus = useChatStore((s) => s.sessionStatus);
  const sandboxFailed = useChatStore((s) => s.sandboxStatus?.stage === "failed");
  const subagentRoutingOverride = useChatStore((s) => s.subagentRoutingOverride);
  const mcpStartupActive = useChatStore((s) => s.mcpStartup !== null);
  const conversationId = useChatStore((s) => s.conversationId);
  const loadingConversation = useChatStore((s) => s.loadingConversation);
  // A floating launch's note shows in the transcript until its message is in it or on the server.
  const launchNote = useLaunchNoteFor(conversationId);
  const noteShown = shownLaunchNote(launchNote, {
    hasCommitted: launchNote !== undefined && hasCommittedUserMessage(blocks),
    pendingCount: pendingUserMessages.length,
  });
  const noteBubble = useMemo(() => (noteShown ? launchNoteBubble(noteShown) : null), [noteShown]);
  const tasks = useSessionTasks(conversationId ?? undefined, true);
  const tasksToolbarHost = useChatPaneTasksHost(conversationId);
  // A strip showing the preview keeps room for it as its pane narrows.
  const tasksInStrip = !!tasksToolbarHost && hasTaskPreview(tasks);
  useLayoutEffect(() => {
    if (!conversationId || !tasksInStrip) return;
    setChatPaneTasksShown(conversationId, true);
    return () => setChatPaneTasksShown(conversationId, false);
  }, [conversationId, tasksInStrip]);
  const hasTasks = hasTaskPreview(tasks);
  // Task markers link to the tasks in the Tasks tab now; keyed by their IDs so
  // the markers re-render only when that list changes.
  const taskIdsKey = tasks.progress.map((item) => item.step.id).join("\n");
  const taskMarkers = useMemo(
    () =>
      conversationId
        ? { conversationId, taskIds: new Set(taskIdsKey ? taskIdsKey.split("\n") : []) }
        : null,
    [conversationId, taskIdsKey],
  );

  // Build bubbles once per blocks/activeResponse change. Per-surface reuse
  // cache so a streaming append rebuilds only the active bubble, reusing the
  // finalized prefix by reference. Pending user messages (POSTed but not yet
  // acked) render as trailing user bubbles so the input is visible immediately.
  // Undelivered startup messages replace their pending bubbles, where they
  // were sent.
  const bubbleCacheRef = useRef<BubbleCache>(createBubbleCache());
  const bubbles = useMemo<Bubble[]>(() => {
    const committed = stripGatedSubagentRoutingChips(
      reorderCommittedRequestElicitations(
        buildBubbles(
          blocks,
          activeResponse,
          bubbleCacheRef.current,
          interruptedResponseIds,
          computeIsWorking(sessionStatus),
        ),
      ),
      subagentRoutingOverride,
    );
    const author = getCurrentAuthorId();
    return [
      ...withUncommittedUserBubbles(
        committed,
        noteBubble ? [noteBubble] : pendingUserMessages,
        failedInputs,
        author,
        failedUploads,
        failedInputs.length > 0 ? orderedTranscriptItemIds(loadedItemIds, blocks) : [],
      ),
      // Sends a rate limit refused wait to go again where they were sent, after the rest.
      ...buildRateLimitedBubbles(
        queuedMessages.filter((m) => m.conversationId === conversationId),
        author,
        { retry: steerMessage, remove: dequeueMessage },
      ),
    ];
  }, [
    blocks,
    loadedItemIds,
    activeResponse,
    interruptedResponseIds,
    pendingUserMessages,
    noteBubble,
    failedUploads,
    failedInputs,
    queuedMessages,
    conversationId,
    steerMessage,
    dequeueMessage,
    subagentRoutingOverride,
    sessionStatus,
  ]);

  const pendingElicitations = useMemo(() => collectPendingElicitations(bubbles), [bubbles]);
  // A message still sending, failed or queued shows below the newest reply, so nothing pins under it.
  const showsUncommitted = useMemo(() => showsUncommittedBelowReply(bubbles), [bubbles]);
  const factoryPins = useFactoryCardPins(blocks, showsUncommitted ? null : conversationId);
  const hideSessionMessages = usePeerSessionMessageDisplay() === "hide";
  const streamBubbles = useMemo(
    () =>
      visibleTranscriptBubbles(
        pendingElicitations.length === 0 ? bubbles : stripPendingElicitations(bubbles),
        hideSessionMessages,
      ),
    [bubbles, pendingElicitations.length, hideSessionMessages],
  );
  const committedUserIds = useMemo(() => {
    const ids = new Set<string>();
    for (const block of blocks) {
      if (
        ((block.type === "user_message" && !isSystemUserContent(block.content)) ||
          isTerminalCommandInput(block)) &&
        block.ctx.itemId !== null
      ) {
        ids.add(block.ctx.itemId);
      }
    }
    return ids;
  }, [blocks]);
  // Keep every bubble-derived surface on one coherent model so the
  // rail/spacer/indicators always describe the rows being rendered.
  const display = useMemo(
    () => ({
      conversationId,
      bubbles,
      streamBubbles,
      pendingElicitations,
      blockCount: blocks.length,
      committedUserIds,
      hasCommittedAnchor:
        committedUserIds.size > 0 || blocks.some((block) => block.type !== "user_message"),
      hasTasks,
      mcpStartupActive,
      hasMoreHistory,
      loadingMoreHistory,
      showsWorking,
    }),
    [
      conversationId,
      bubbles,
      streamBubbles,
      pendingElicitations,
      blocks,
      committedUserIds,
      hasTasks,
      mcpStartupActive,
      hasMoreHistory,
      loadingMoreHistory,
      showsWorking,
    ],
  );
  const [nativeFindConversationId, setNativeFindConversationId] = useState<string | null>(null);
  useEffect(() => setNativeFindConversationId(null), [conversationId]);
  useEffect(() => {
    const handleFind = (event: globalThis.KeyboardEvent) => {
      if (!display.conversationId || !isNativeFindShortcut(event)) return;
      // Native find runs after keydown dispatch. Commit every row before the
      // browser scans the DOM so off-screen messages participate.
      flushSync(() => setNativeFindConversationId(display.conversationId));
    };
    window.addEventListener("keydown", handleFind);
    // The desktop Edit > Find… menu opens its find bar without a keydown.
    const unsubscribeFindOpened = onFindOpened(() => {
      if (display.conversationId) setNativeFindConversationId(display.conversationId);
    });
    return () => {
      window.removeEventListener("keydown", handleFind);
      unsubscribeFindOpened();
    };
  }, [display.conversationId]);
  const disableVirtualization = nativeFindConversationId === display.conversationId;
  const [searchParams] = useSearchParams();
  const messageId = searchParams.get(MESSAGE_QUERY_PARAM);

  // Virtualizer-derived geometry (scroll handle, active turn, range nonce),
  // published by VirtualBubbleList. The rail reads the active turn and the
  // spacer the range nonce, all from the virtualizer's model rather than the
  // windowed DOM. `scrollToItem` is held in a ref so `ensureItemVisible` keeps a
  // stable identity; the reactive fields are lifted to state.
  const scrollToItemRef = useRef<((itemId: string) => boolean) | null>(null);
  const [activeTurnId, setActiveTurnId] = useState<string | null>(null);
  const [spacerMeasureNonce, setSpacerMeasureNonce] = useState(0);
  const onGeometryChange = useCallback((geometry: TranscriptGeometry) => {
    scrollToItemRef.current = geometry.scrollToItem;
    setActiveTurnId(geometry.activeTurnId);
    setSpacerMeasureNonce(geometry.rangeNonce);
  }, []);
  const ensureItemVisible = useCallback(
    (itemId: string) => scrollToItemRef.current?.(itemId) ?? false,
    [],
  );

  // Single nav instance shared by hotkey + buttons. System-message bubbles are
  // excluded — the hotkey is for navigating real user turns, not markers.
  // Hidden messages from other sessions aren't turns the reader can reach either.
  const userMessageIds = useMemo(
    () =>
      display.bubbles
        .filter((bubble) => isUserTurnBubble(bubble, hideSessionMessages))
        .map((bubble) => bubble.itemId),
    [display.bubbles, hideSessionMessages],
  );
  const nav = useUserMessageNav(userMessageIds, ensureItemVisible, scroller?.el);
  useMessageDeepLink(conversationId ?? null, {
    root: scroller?.el,
    ensureMessageVisible: ensureItemVisible,
    ready: display.conversationId === conversationId && !!scroller?.el && !!scrollToItemRef.current,
    rangeNonce: spacerMeasureNonce,
  });

  const lastAssistantIndex = useMemo(
    () => liveCandidateAssistantIndex(display.streamBubbles),
    [display.streamBubbles],
  );

  // Message steps: the registry's chords with quick_pick_palette, which leave Ctrl+Alt+Shift+↑/↓
  // to session steps off macOS; otherwise any Cmd+Alt+↑/↓ (Ctrl+Alt on Windows and Linux).
  const registryMessageSteps = useQuickPickPaletteEnabled();
  useMessageNavHotkeys(nav, registryMessageSteps);
  useEffect(() => {
    if (registryMessageSteps) return;
    const handler = (e: globalThis.KeyboardEvent) => {
      if (!hasCommandModifier(e) || !e.altKey) return;
      if (e.key !== "ArrowUp" && e.key !== "ArrowDown") return;
      if (e.defaultPrevented) return;
      e.preventDefault();
      if (e.key === "ArrowUp") nav.goPrev();
      else nav.goNext();
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [nav, registryMessageSteps]);

  const showWorkingIndicator =
    !sandboxFailed && shouldShowWorkingIndicator(display.showsWorking, display.bubbles);
  const hasPinnedBanner = display.hasTasks;
  // A downstream build's banners (see shell/extensionSlots.tsx). The default adds none.
  const extensionBanners = useTranscriptBanners({ conversationId });
  const empty = display.bubbles.length === 0 && !showWorkingIndicator && !display.mcpStartupActive;
  const emptyState =
    empty && !sandboxLaunching && !sandboxFailed ? (
      <ConversationEmptyState>
        <div className="space-y-1.5">
          <h3 className="text-2xl font-medium tracking-[-0.02em]">What should we work on?</h3>
          <p className="text-muted-foreground text-ui">
            {agentsError
              ? `Failed to load agents: ${agentsError instanceof Error ? agentsError.message : String(agentsError)}`
              : "Send a message to get started."}
          </p>
        </div>
      </ConversationEmptyState>
    ) : null;
  return (
    <TaskMarkersProvider value={taskMarkers}>
      {/* Task preview pinned above the thread, or in the chat card's own toolbar row when it
      has one. Sibling of the viewport (not an overlay) so it shrinks the scroll area rather than
      covering messages. Self-hides with no tasks. */}
      {conversationId &&
        (tasksToolbarHost ? (
          createPortal(
            <ChatTasksPreview conversationId={conversationId} tasks={tasks} inToolbar />,
            tasksToolbarHost,
          )
        ) : (
          <ChatTasksPreview
            conversationId={conversationId}
            tasks={tasks}
            className="mt-14 md:mt-12"
          />
        ))}
      {/* Wrapper div gives us a ref to scope the SelectionPopup to the
      conversation area without requiring Conversation to forward refs. */}
      <div
        ref={setConversationEl}
        className="session-chat-transcript @container/chat relative flex min-h-0 flex-1 overflow-hidden"
      >
        <Conversation
          className={cn(
            !isMobileViewport &&
              (hasPinnedBanner ? "chat-scroll-composer-fade" : "chat-scroll-fade"),
            "flex-1",
          )}
        >
          <ConversationContent
            scrollClassName="transcript-hide-native-scrollbar"
            className={cn(
              "chat-conversation-content mx-auto w-full gap-4 px-4 pb-6 md:px-[clamp(0px,calc((var(--chat-column-width)+3.5rem-100cqi)*0.5),1.75rem)]",
              hasPinnedBanner ? "pt-4" : "pt-20",
              // In a chat pane, the panes view and the pane's strip already clear the header.
              "in-data-chat-pane-body-host:pt-4",
              CHAT_COLUMN_WIDTH,
            )}
          >
            {/* Scroll helpers — must live inside StickToBottom to access context. */}
            <ScrollToBottomOnSend nonce={sendScrollNonce} />
            <KeepBottomOnResize />
            <HistoryAutoLoader
              scrollElement={scroller?.el ?? null}
              rowCount={display.streamBubbles.length}
            />
            {!hasMoreHistory && !loadingConversation && conversationId ? (
              <FactorySessionIdentity sessionId={conversationId} canGreetOwner={canGreetOwner}>
                {emptyState}
              </FactorySessionIdentity>
            ) : (
              emptyState
            )}
            {empty ? (
              sandboxLaunching || sandboxFailed ? (
                <RunnerStartingIndicator variant="hero" />
              ) : null
            ) : (
              <DisplayedTranscriptContext.Provider value={display.conversationId ?? null}>
                {/* Older pages prepend here while their request is in flight. */}
                {display.loadingMoreHistory && <HistoryLoadingIndicator />}
                <FactoryTicketLinksProvider sessionId={display.conversationId}>
                  <FactoryCardPinsProvider pins={factoryPins}>
                    <VirtualBubbleList
                      bubbles={display.streamBubbles}
                      scrollEl={scroller?.el ?? null}
                      lastAssistantIndex={lastAssistantIndex}
                      showsWorking={display.showsWorking}
                      sessionIdle={sessionStatus === "idle"}
                      conversationId={display.conversationId}
                      hasTasks={display.hasTasks}
                      loadingMoreHistory={display.loadingMoreHistory}
                      disableVirtualization={disableVirtualization}
                      recoveryDisabled={readOnly}
                      messageId={messageId}
                      onGeometryChange={onGeometryChange}
                    />
                    {/* The newest reply's waiting mandate proposal and team, pinned at its end. */}
                    <PinnedFactoryCards pins={factoryPins} />
                  </FactoryCardPinsProvider>
                </FactoryTicketLinksProvider>
                {/* Pending elicitation cards, floated to the bottom of the chat
                so an outstanding question stays in view. Newest renders last,
                nearest the composer. Above the Working… indicator. */}
                {display.pendingElicitations.map((item) => (
                  <Message
                    key={item.elicitationId}
                    from="assistant"
                    className="max-w-full"
                    data-testid="bottom-elicitation"
                    data-message-id={item.elicitationId}
                  >
                    <MessageContent className="w-full">
                      {/* Pending cards render ONLY here (stripPendingElicitations
                          lifts them out of the inline stream), so gating this one
                          callsite covers every actionable approval. */}
                      <ElicitationCard item={item} readOnly={readOnly} />
                    </MessageContent>
                  </Message>
                ))}
                {/* Working… shimmer, lit for the whole busy turn. */}
                <WorkingIndicatorRow
                  key={display.conversationId ?? "landing"}
                  show={showWorkingIndicator}
                  handoff={replyHandoff(display.streamBubbles)}
                />
                {/* Managed-sandbox launch status; only when Working is absent. */}
                {!showWorkingIndicator && <RunnerStartingIndicator variant="row" />}
                {/* MCP-server startup band (codex-native); clears once the
                round settles (failures stay in host logs, not the chat). */}
                <McpStartupIndicator />
              </DisplayedTranscriptContext.Provider>
            )}
            {/* Frames the initially loaded turn at the top of the viewport. */}
            <LatestTurnSpacer
              key={display.conversationId ?? "landing"}
              scrollElement={scroller?.el ?? null}
              conversationId={display.conversationId}
              blockCount={display.blockCount}
              committedUserIds={display.committedUserIds}
              anchorBubbles={display.streamBubbles}
              hasCommittedAnchor={display.hasCommittedAnchor}
              topGapPx={display.hasTasks ? 16 : undefined}
              measureRef={spacerMeasureRef}
              remeasureNonce={spacerMeasureNonce}
            />
          </ConversationContent>
          {/* After the content, so the scroll element's ref is attached when its layout effect runs. */}
          <ConversationScrollRefBridge onScroller={setScroller} />
          <TranscriptPaletteCommands
            conversationId={display.conversationId}
            bubbles={display.streamBubbles}
            messageNav={nav}
          />
          <ConversationScrollButton
            className={
              isMobileViewport
                ? "bottom-[calc(var(--session-composer-height,0px)+1rem)]"
                : undefined
            }
          />
        </Conversation>
        {/* Constant-height scrollbar. Sibling of Conversation so it escapes the
        chat-scroll-fade mask. */}
        <TranscriptScrollbar scroller={scroller} topInset={display.hasTasks ? 12 : undefined} />
        {/* Hover the top edge to reveal a pill that loads all older history. */}
        <JumpToTopButton
          containerEl={containerEl}
          scroller={scroller}
          hasMoreHistory={display.hasMoreHistory}
        />
        {/* Too-many-tabs and sandbox-launch warnings, siblings of Conversation. */}
        <FloatingBannerStack>
          <StreamBudgetBanner />
          <SandboxActionBanner />
          {extensionBanners.floating}
        </FloatingBannerStack>
        {/* Left-edge minimap: one tick per turn. Desktop-only. */}
        {!isMobileViewport && (
          <TranscriptTurnRail
            conversationId={display.conversationId}
            bubbles={display.bubbles}
            hideSessionMessages={hideSessionMessages}
            hasMoreHistory={display.hasMoreHistory}
            loadingMoreHistory={display.loadingMoreHistory}
            ensureItemVisible={ensureItemVisible}
            activeTurnId={activeTurnId}
          />
        )}
      </div>
    </TaskMarkersProvider>
  );
}

interface TranscriptTurnRailProps {
  conversationId: string | null;
  bubbles: readonly Bubble[];
  hideSessionMessages: boolean;
  hasMoreHistory: boolean;
  loadingMoreHistory: boolean;
  ensureItemVisible: (id: string) => boolean;
  activeTurnId: string | null;
}

export function TranscriptTurnRail(props: TranscriptTurnRailProps) {
  const key = props.conversationId === null ? "landing" : `session:${props.conversationId}`;
  return <DeferredTranscriptTurnRail key={key} {...props} />;
}

function DeferredTranscriptTurnRail(props: TranscriptTurnRailProps) {
  const [ready, setReady] = useState(false);
  useEffect(() => {
    let frame = requestAnimationFrame(() => {
      frame = requestAnimationFrame(() => startTransition(() => setReady(true)));
    });
    return () => cancelAnimationFrame(frame);
  }, []);

  return ready ? <TranscriptTurnRailContent {...props} /> : null;
}

function TranscriptTurnRailContent({
  bubbles,
  hideSessionMessages,
  hasMoreHistory,
  loadingMoreHistory,
  ensureItemVisible,
  activeTurnId,
}: TranscriptTurnRailProps) {
  const turnsRef = useRef<readonly Turn[]>([]);
  const inputRef = useRef({ bubbles, hideSessionMessages });
  const startRef = useRef<(() => void) | null>(null);
  const [result, setResult] = useState<{
    turns: readonly Turn[];
    hideSessionMessages: boolean;
  } | null>(null);

  useEffect(() => {
    let timer = 0;
    let running = false;
    let cancelled = false;
    const start = () => {
      if (running) return;
      running = true;
      const input = inputRef.current;
      let deadline = 0;
      const chunks = transcriptTurnChunks(
        input.bubbles,
        turnsRef.current,
        input.hideSessionMessages,
        () => performance.now() >= deadline,
      );
      const step = () => {
        if (cancelled) return;
        deadline = performance.now() + 4;
        const next = chunks.next();
        if (!next.done) {
          timer = window.setTimeout(step, 0);
          return;
        }
        turnsRef.current = next.value;
        startTransition(() =>
          setResult({ turns: next.value, hideSessionMessages: input.hideSessionMessages }),
        );
        running = false;
        // Finish a snapshot before taking the newest input so streaming can't starve the rail.
        if (inputRef.current !== input) start();
      };
      timer = window.setTimeout(step, 0);
    };
    startRef.current = start;
    start();
    return () => {
      cancelled = true;
      window.clearTimeout(timer);
      startRef.current = null;
    };
  }, []);
  useEffect(() => {
    if (
      inputRef.current.bubbles === bubbles &&
      inputRef.current.hideSessionMessages === hideSessionMessages
    )
      return;
    inputRef.current = { bubbles, hideSessionMessages };
    startRef.current?.();
  }, [bubbles, hideSessionMessages]);

  if (!result || result.hideSessionMessages !== hideSessionMessages) return null;
  return (
    <TurnRail
      turns={result.turns}
      hasMoreHistory={hasMoreHistory}
      loadingMoreHistory={loadingMoreHistory}
      ensureItemVisible={ensureItemVisible}
      activeTurnId={activeTurnId}
    />
  );
}

/**
 * The user turn that owns a given bubble index: the nearest user bubble at or
 * before it (a turn spans from its user bubble to the next). Falls back to the
 * first user turn when the index sits above every one. Pure so the active-tick
 * mapping is testable without the virtualizer, which supplies `midIndex` via
 * `getVirtualItemForOffset` — a lookup over ALL items, so it resolves a turn
 * whose row is windowed out above or below the viewport just the same.
 */
export function activeTurnIdAtBubbleIndex(bubbles: Bubble[], midIndex: number): string | null {
  const isUserTurn = (b: Bubble): b is Extract<Bubble, { kind: "user" }> =>
    b.kind === "user" && !isSystemBubble(b);
  if (bubbles.length === 0) return null;
  const start = Math.min(Math.max(midIndex, 0), bubbles.length - 1);
  for (let i = start; i >= 0; i--) {
    const b = bubbles[i];
    if (b && isUserTurn(b)) return b.itemId;
  }
  return bubbles.find(isUserTurn)?.itemId ?? null;
}

/**
 * Windows the bubble list off the StickToBottom scroll container so only the
 * on-screen slice mounts — switching into a long conversation no longer pays to
 * mount every bubble's markdown/tool subtree at once.
 *
 * The window is one flex child of the content div, sized to the full measured
 * height (`getTotalSize`), with mounted rows padded to their offsets. Keeping the
 * wrapper at full height preserves `scrollHeight`, so StickToBottom's
 * at-bottom math, the TranscriptScrollbar, and the LatestTurnSpacer all keep
 * measuring the whole transcript even though most rows are unmounted. Rows are
 * keyed by `bubbleKey` so measured heights follow a bubble across a streaming
 * rebuild or a history prepend.
 */
/**
 * Transcript geometry derived from the virtualizer's model (all items, mounted
 * or not) — the single source of truth the rail and spacer read instead of
 * scanning the windowed DOM.
 */
export interface TranscriptGeometry {
  /** Pulls a turn's row into the mounted window; false if its id isn't found. */
  scrollToItem: (itemId: string) => boolean;
  /** itemId of the user turn owning the viewport midpoint, or null. */
  activeTurnId: string | null;
  /** Bumps whenever the mounted range changes, so the spacer can re-measure a
   *  windowed-out anchor that has since remounted. */
  rangeNonce: number;
}

export type TranscriptViewSnapshot =
  | { atBottom: true }
  | {
      atBottom: false;
      anchorKey: string | null;
      anchorOffset: number;
      fallbackOffset: number;
    };

export function captureTranscriptViewSnapshot({
  atBottom,
  scrollTop,
  anchor,
}: {
  atBottom: boolean;
  scrollTop: number;
  anchor?: { key: string; start: number };
}): TranscriptViewSnapshot {
  if (atBottom) return { atBottom: true };
  return {
    atBottom: false,
    anchorKey: anchor?.key ?? null,
    anchorOffset: anchor ? anchor.start - scrollTop : 0,
    fallbackOffset: Math.round(scrollTop),
  };
}

export function resolveTranscriptViewOffset(
  snapshot: Exclude<TranscriptViewSnapshot, { atBottom: true }>,
  getAnchorStart: (key: string) => number | undefined,
): number {
  const anchorStart = snapshot.anchorKey === null ? undefined : getAnchorStart(snapshot.anchorKey);
  return anchorStart === undefined
    ? snapshot.fallbackOffset
    : Math.max(0, anchorStart - snapshot.anchorOffset);
}

const MAX_CACHED_VIEWS = 24;
const transcriptViewCache = new Map<string, TranscriptViewSnapshot>();
function rememberTranscriptView(convId: string, snap: TranscriptViewSnapshot): void {
  transcriptViewCache.delete(convId); // re-insert to refresh LRU order
  transcriptViewCache.set(convId, snap);
  while (transcriptViewCache.size > MAX_CACHED_VIEWS) {
    const oldest = transcriptViewCache.keys().next().value;
    if (oldest === undefined) break;
    transcriptViewCache.delete(oldest);
  }
}
/** Physical "is this scroll element at (or within a hair of) its bottom". */
const BOTTOM_EPSILON_PX = 8;
/** Space between virtualized rows, shared by the virtualizer's offsets and the list's layout. */
const ROW_GAP_PX = 24;
const RESTORE_CANCEL_EVENTS = ["wheel", "touchstart", "pointerdown", "keydown"] as const;
function bubbleIndexForItem(bubbles: readonly Bubble[], itemId: string): number {
  const index = bubbles.findIndex(
    (bubble) =>
      (bubble.kind === "user" && bubble.itemId === itemId) ||
      (bubble.kind === "assistant" && bubble.responseId === itemId),
  );
  return index < 0 ? bubbles.findLastIndex((bubble) => bubbleHasMarker(bubble, itemId)) : index;
}
/**
 * Re-apply `pin` every frame while row heights settle, for the restore budget or until
 * the reader scrolls, taps, or types. Returns a function that stops it early.
 */
export function pinUntilSettled(
  scrollEl: HTMLElement,
  pin: () => void,
  isCurrent: () => boolean,
  onFinish: () => void,
): () => void {
  const deadline = performance.now() + SCROLL_RESTORE_BUDGET_MS;
  let frame = 0;
  let done = false;
  const finish = () => {
    if (done) return;
    done = true;
    cancelAnimationFrame(frame);
    for (const type of RESTORE_CANCEL_EVENTS) scrollEl.removeEventListener(type, finish);
    onFinish();
  };
  const tick = () => {
    if (done || !isCurrent()) return;
    if (performance.now() >= deadline) {
      finish();
      return;
    }
    pin();
    frame = requestAnimationFrame(tick);
  };
  for (const type of RESTORE_CANCEL_EVENTS) {
    scrollEl.addEventListener(type, finish, { passive: true });
  }
  pin();
  frame = requestAnimationFrame(tick);
  return finish;
}

export function VirtualBubbleList({
  bubbles,
  scrollEl,
  lastAssistantIndex,
  showsWorking,
  sessionIdle,
  conversationId,
  hasTasks,
  loadingMoreHistory,
  disableVirtualization,
  recoveryDisabled = false,
  messageId,
  onGeometryChange,
}: {
  bubbles: Bubble[];
  scrollEl: HTMLElement | null;
  lastAssistantIndex: number;
  showsWorking: boolean;
  sessionIdle: boolean;
  conversationId: string | null | undefined;
  hasTasks: boolean;
  loadingMoreHistory: boolean;
  disableVirtualization: boolean;
  /** Hide retry/recovery controls when the surrounding session is read-only. */
  recoveryDisabled?: boolean;
  messageId?: string | null;
  /** Publishes virtualizer-derived geometry up to the rail/spacer. */
  onGeometryChange: (geometry: TranscriptGeometry) => void;
}) {
  const ctx = useStickToBottomContext() as ReturnType<typeof useStickToBottomContext> & {
    stopScroll: () => void;
    state: { isAtBottom: boolean; escapedFromLock: boolean; scrollTop: number };
  };
  const ctxRef = useRef(ctx);
  ctxRef.current = ctx;
  // A commit can transiently shorten the transcript and clamp a following reader to that height.
  // Re-pin only a reader the commit moved up from the end (the library pins 1px short of it);
  // a user scroll lands in its own task.
  const followingScrollTopRef = useRef<number | null>(null);
  followingScrollTopRef.current =
    scrollEl &&
    ctx.state.isAtBottom &&
    !ctx.state.escapedFromLock &&
    scrollEl.scrollHeight - scrollEl.clientHeight - scrollEl.scrollTop <= 2
      ? scrollEl.scrollTop
      : null;
  useLayoutEffect(() => {
    const recorded = followingScrollTopRef.current;
    const { isAtBottom, escapedFromLock } = ctxRef.current.state;
    if (!scrollEl || recorded === null || !isAtBottom || escapedFromLock) return;
    if (scrollEl.scrollTop >= recorded) return;
    const bottom = scrollEl.scrollHeight - scrollEl.clientHeight;
    if (bottom - scrollEl.scrollTop > 1) ctxRef.current.state.scrollTop = bottom;
  });
  const storeConvId = useChatStore((s) => s.conversationId);
  // A queued follow-up is sent as soon as the turn ends, so the reply's actions would
  // only show for a frame.
  const followUpQueued = useChatStore(
    (s) => sendableQueuedHead(s.queuedMessages, conversationId) !== null,
  );
  const actionsPersist = sessionIdle && !followUpQueued;
  const restoringRef = useRef<string | null>(null);
  const latestSnapshotRef = useRef<{
    conversationId: string;
    snapshot: TranscriptViewSnapshot;
  } | null>(null);
  const lastBottomPositionRef = useRef<{
    conversationId: string;
    top: number;
    bottom: number;
  } | null>(null);
  const lastMessageIndex = useMemo(
    () =>
      bubbles.findLastIndex(
        (bubble) =>
          bubble.kind === "assistant" || (bubble.kind === "user" && !isSystemBubble(bubble)),
      ),
    [bubbles],
  );

  const wrapperRef = useRef<HTMLDivElement>(null);
  useLayoutEffect(() => {
    const wrapper = wrapperRef.current;
    if (!wrapper || !scrollEl || disableVirtualization) return;
    const observer = new MutationObserver((mutations) => {
      if (
        !mutations.some(
          (mutation) =>
            mutation.target instanceof HTMLElement &&
            mutation.target.dataset.streamdown === "code-block" &&
            mutation.removedNodes.length > 0,
        )
      )
        return;
      const previous = lastBottomPositionRef.current;
      const state = ctxRef.current.state;
      if (
        !previous ||
        previous.conversationId !== conversationId ||
        !state.isAtBottom ||
        state.escapedFromLock
      )
        return;
      const bottom = scrollEl.scrollHeight - scrollEl.clientHeight;
      // Code-block replacement can clamp scrollTop even when the final height is unchanged.
      if (bottom === previous.bottom && scrollEl.scrollTop < previous.top) {
        state.scrollTop = bottom - 1;
      }
    });
    observer.observe(wrapper, { childList: true, subtree: true });
    return () => observer.disconnect();
  }, [conversationId, disableVirtualization, scrollEl]);
  // The list isn't the scroll container's first child — indicators, padding,
  // and the task tracker sit above it — so its top offset feeds the virtualizer
  // as scrollMargin. Without it every row's computed `start` is shifted and the
  // wrong window mounts. It goes stale whenever content ABOVE the list changes
  // height without changing `bubbles.length` (the history-loading indicator
  // toggling, the `pt-4 ↔ pt-20` task padding), so it is remeasured by watching
  // the content element — which reflows on any such change — not just the
  // scroll container (whose box size those changes leave untouched).
  const [scrollMargin, setScrollMargin] = useState(0);
  // The list's last measured offset, per scroll element, so a change in what
  // sits above the list can be told apart from a conversation switch.
  const listOffsetRef = useRef<{ el: HTMLElement; offset: number; scrollable: boolean } | null>(
    null,
  );
  const measureListOffsetRef = useRef<((observed: boolean) => void) | null>(null);
  useLayoutEffect(() => {
    const wrapper = wrapperRef.current;
    if (!wrapper || !scrollEl) return;
    const measure = (observed: boolean) => {
      const offset =
        wrapper.getBoundingClientRect().top -
        scrollEl.getBoundingClientRect().top +
        scrollEl.scrollTop;
      // Content above the list changed height (the history indicator toggling,
      // the task tracker mounting) while the reader is scrolled into the
      // transcript: move by the same amount so the rows under them stay put.
      // This and the prepend hold below compensate disjoint changes: the list's
      // offset is scroll-invariant and only in-flow content above it moves it,
      // while the hold measures purely inside the list. Neither sees the other's
      // change, so their writes add rather than double-count.
      // Native scroll anchoring would also answer the virtualizer's own row
      // corrections, so it is off for this scroller (data-virtualized-transcript).
      // Outside a restore, only the observer sees the net change per painted
      // frame; a layout effect can catch the indicator mid unmount-and-remount.
      // At the very top the indicator is meant to be seen, so nothing moves there.
      // While the transcript is shorter than its viewport the column is
      // bottom-aligned, so the list's offset moves with every growth; only a
      // scrollable transcript's offset reflects content above the list.
      const scrollable = scrollEl.scrollHeight - scrollEl.clientHeight > 1;
      if (observed) {
        const previous = listOffsetRef.current;
        listOffsetRef.current = { el: scrollEl, offset, scrollable };
        // With virtualization off (native find) the browser's own anchoring is
        // on and handles this; writing too would double it.
        if (
          !disableVirtualization &&
          previous?.el === scrollEl &&
          previous.scrollable &&
          scrollable &&
          Math.abs(offset - previous.offset) >= 1 &&
          scrollEl.scrollTop > 0
        ) {
          ctxRef.current.state.scrollTop = scrollEl.scrollTop + (offset - previous.offset);
        }
      } else if (listOffsetRef.current?.el !== scrollEl) {
        listOffsetRef.current = { el: scrollEl, offset, scrollable };
      }
      setScrollMargin((prev) => (Math.abs(prev - offset) >= 1 ? offset : prev));
    };
    measureListOffsetRef.current = measure;
    measure(false);
    if (typeof ResizeObserver === "undefined") {
      return () => {
        measureListOffsetRef.current = null;
      };
    }
    let viewportHeight = scrollEl.clientHeight;
    const observer = new ResizeObserver(() => {
      const nextViewportHeight = scrollEl.clientHeight;
      if (viewportHeight === 0 && nextViewportHeight > 0) {
        // The browser can restore scrollTop without firing scroll when a hidden view returns.
        scrollEl.dispatchEvent(new Event("scroll"));
      }
      viewportHeight = nextViewportHeight;
      measure(true);
    });
    observer.observe(scrollEl); // viewport height changes
    if (wrapper.parentElement) observer.observe(wrapper.parentElement); // content reflow above
    return () => {
      observer.disconnect();
      measureListOffsetRef.current = null;
    };
  }, [scrollEl, bubbles.length, hasTasks, disableVirtualization]);

  // Marks the scroller as virtualized so the stylesheet turns native scroll
  // anchoring off: the transcript holds its own position (see the prepend and
  // list-offset compensation above and below), and the browser adjusting for
  // the same in-flow change would double-count it.
  useLayoutEffect(() => {
    if (!scrollEl || disableVirtualization) return;
    scrollEl.setAttribute("data-virtualized-transcript", "");
    return () => scrollEl.removeAttribute("data-virtualized-transcript");
  }, [scrollEl, disableVirtualization]);

  // True from the render that lands a history prepend until its layout effect
  // has held the reader's position. Rows measured in that window are accounted
  // for by the hold with their measured sizes, so react-virtual's own per-row
  // scroll adjustment for them would double-count; the hold turns it off for
  // exactly that window. Set during render: this subtree renders synchronously
  // (no transitions or suspense), so every flagged render commits.
  const prependCommitRef = useRef(false);
  // Row keys under which bubbles render; see the rename handling below the virtualizer.
  const rowKeyAliasRef = useRef(new Map<string, string>());
  // Row keys whose bubble was renamed by the prepend being committed.
  const renamedRowKeysRef = useRef(new Set<string>());
  const renderedBubblesRef = useRef<readonly Bubble[]>([]);
  const renderedFirstKeyRef = useRef<string | undefined>(undefined);
  const prevFirstKeyRef = useRef<string | undefined>(undefined);
  const previousLoadingMoreHistoryRef = useRef(false);
  const undeliveredRowSnapshotRef = useRef<{ key: string; start: number; end: number }[]>([]);
  // Mounted rows with the offsets they hold, refreshed every render that is not
  // a prepend (react-virtual re-renders after each measurement, so this tracks
  // measured offsets) and after a prepend's own measurements below. The prepend
  // render leaves it alone: its offsets are pre-measure estimates, and the hold
  // needs the offsets from before the page landed.
  const rowSnapshotRef = useRef<{ key: string; start: number; end: number }[]>([]);
  // The list is reused across conversation switches; every baseline here
  // (row keys, offsets, the list's own offset) describes one conversation.
  const baselineConversationRef = useRef(conversationId);
  const needsViewportHandoffRef = useRef(true);
  if (baselineConversationRef.current !== conversationId) {
    baselineConversationRef.current = conversationId;
    needsViewportHandoffRef.current = true;
    listOffsetRef.current = null;
    rowKeyAliasRef.current.clear();
    renamedRowKeysRef.current.clear();
    renderedBubblesRef.current = [];
    renderedFirstKeyRef.current = undefined;
    rowSnapshotRef.current = [];
    undeliveredRowSnapshotRef.current = [];
    prevFirstKeyRef.current = undefined;
    previousLoadingMoreHistoryRef.current = false;
  }
  useLayoutEffect(() => {
    previousLoadingMoreHistoryRef.current = loadingMoreHistory;
  }, [conversationId, loadingMoreHistory]);

  // An assistant bubble is keyed by its first item, so a history page that
  // continues the top turn renames it. Keep rendering it under the key its row
  // already has: React keeps the node (a remount replays the action row's hover
  // fade on every page) and react-virtual keeps the measured height.
  // Undelivered copies can stay at the top across history prepends, so they
  // cannot identify the first historical row.
  const firstHistoricalIndex = bubbles.findIndex(
    (bubble) => bubble.kind !== "user" || !bubble.undelivered,
  );
  const firstBubbleKey =
    firstHistoricalIndex < 0 ? undefined : bubbleKey(bubbles[firstHistoricalIndex]!);
  // A copy anchors a page only when it survives below a newly loaded historical row.
  const fallbackRows =
    previousLoadingMoreHistoryRef.current &&
    !loadingMoreHistory &&
    renderedFirstKeyRef.current === undefined &&
    firstHistoricalIndex >= 0
      ? undeliveredRowSnapshotRef.current.filter(
          (row) =>
            bubbles.findIndex((bubble) => bubbleKey(bubble) === row.key) > firstHistoricalIndex,
        )
      : [];
  const previousRenderedKey = renderedFirstKeyRef.current ?? fallbackRows[0]?.key;
  if (
    previousRenderedKey !== undefined &&
    firstBubbleKey !== undefined &&
    firstBubbleKey !== previousRenderedKey
  ) {
    // Flagged in render so the mount-time measurements of this commit's rows
    // (which run before the layout effect below) already see it.
    prependCommitRef.current = true;
    const aliases = rowKeyAliasRef.current;
    const renamed = renamedRowKeysRef.current;
    renamed.clear();
    const currentKeys = new Set(bubbles.map(bubbleKey));
    // Per response, the row key of the assistant bubble that just vanished. A
    // prepend renames at most one bubble per response (the topmost, which the
    // page extends), so one entry per response is enough.
    const vanishedByResponse = new Map<string, string>();
    for (const bubble of renderedBubblesRef.current) {
      const key = bubbleKey(bubble);
      if (bubble.kind === "assistant" && !currentKeys.has(key)) {
        vanishedByResponse.set(bubble.responseId, aliases.get(key) ?? key);
      }
    }
    for (const bubble of bubbles) {
      const key = bubbleKey(bubble);
      if (bubble.kind !== "assistant" || aliases.has(key)) continue;
      const aliasKey = vanishedByResponse.get(bubble.responseId);
      if (aliasKey === undefined) continue;
      aliases.set(key, aliasKey);
      renamed.add(aliasKey);
      vanishedByResponse.delete(bubble.responseId);
    }
    for (const key of aliases.keys()) {
      if (!currentKeys.has(key)) aliases.delete(key);
    }
  }
  renderedFirstKeyRef.current = firstBubbleKey;
  renderedBubblesRef.current = bubbles;
  const rowKey = (bubble: Bubble): string => {
    const key = bubbleKey(bubble);
    return rowKeyAliasRef.current.get(key) ?? key;
  };

  // Finalized bubbles retain their references; only replaced objects need key checks.
  const previousKeyBubblesRef = useRef(bubbles);
  const keyTopologyRef = useRef({ conversationId, bubbles });
  const previousKeyBubbles = previousKeyBubblesRef.current;
  if (
    keyTopologyRef.current.conversationId !== conversationId ||
    previousKeyBubbles.length !== bubbles.length ||
    (previousKeyBubbles !== bubbles &&
      bubbles.some(
        (bubble, index) =>
          bubble !== previousKeyBubbles[index] &&
          bubbleKey(bubble) !== bubbleKey(previousKeyBubbles[index]!),
      ))
  ) {
    keyTopologyRef.current = { conversationId, bubbles };
  }
  previousKeyBubblesRef.current = bubbles;
  const keyTopology = keyTopologyRef.current;
  // Alias changes accompany a prepend/rename or conversation switch, which invalidate this too.
  const getItemKey = useCallback(
    (index: number) => {
      const key = bubbleKey(keyTopology.bubbles[index]!);
      return rowKeyAliasRef.current.get(key) ?? key;
    },
    [keyTopology],
  );

  const virtualizer = useVirtualizer({
    enabled: !disableVirtualization,
    count: bubbles.length,
    getScrollElement: () => scrollEl,
    // Corrected per row by measureElement; a middling bubble keeps the initial
    // total close enough that the first paint doesn't jump.
    estimateSize: () => 280,
    getItemKey,
    gap: ROW_GAP_PX,
    // Each row mounted beyond the viewport is a full markdown render on every session open,
    // and assistant rows often outgrow the viewport, so two rows each side cover a scroll.
    overscan: 2,
    scrollMargin,
    scrollToFn: (offset, options, instance) => {
      if (scrollEl && options.adjustments !== undefined && instance.scrollElement === scrollEl) {
        // Measurement corrections are programmatic, not a reader escaping the lock.
        ctxRef.current.state.scrollTop = offset + options.adjustments;
      } else {
        elementScroll(offset, options, instance);
      }
    },
    // Unrounded, unlike the library default: in-flow rows sit at their exact
    // heights, so rounded sizes would drift each row off its virtual offset.
    measureElement: (element, entry, instance) => {
      const observed = entry?.borderBoxSize?.[0]?.blockSize;
      if (observed !== undefined) return observed;
      // On mount the library falls back to a cached size, else the rounded offsetHeight.
      const key = instance.options.getItemKey(instance.indexFromElement(element));
      return instance.itemSizeCache.has(key)
        ? measureElement(element, entry, instance)
        : element.getBoundingClientRect().height;
    },
  });

  let handoffOffset: number | null = null;
  let handoffHasTarget = false;
  if (
    needsViewportHandoffRef.current &&
    scrollEl &&
    conversationId &&
    storeConvId === conversationId &&
    bubbles.length > 0 &&
    !disableVirtualization
  ) {
    // A newly attached scroller can follow an earlier zero-sized render.
    if (virtualizer.scrollElement !== scrollEl && scrollEl.clientHeight > 0) {
      virtualizer.scrollRect = { width: scrollEl.clientWidth, height: scrollEl.clientHeight };
    }
    // Rebuild the new conversation's measurements before reading the first range.
    const total = virtualizer.getTotalSize();
    const saved = transcriptViewCache.get(conversationId);
    const targetIndex = messageId ? bubbleIndexForItem(bubbles, messageId) : -1;
    const target = targetIndex < 0 ? undefined : virtualizer.measurementsCache[targetIndex];
    const maxOffset = Math.max(0, scrollMargin + total - scrollEl.clientHeight);
    if (target) {
      handoffHasTarget = true;
      handoffOffset = Math.max(
        0,
        Math.min(maxOffset, target.start + (target.size - scrollEl.clientHeight) / 2),
      );
    } else if (!messageId && saved && !saved.atBottom) {
      handoffOffset = resolveTranscriptViewOffset(saved, (key) => {
        const index = bubbles.findIndex((bubble) => bubbleKey(bubble) === key);
        return virtualizer.measurementsCache[index]?.start;
      });
    } else {
      handoffOffset = maxOffset;
    }
    virtualizer.scrollOffset = handoffOffset;
  }

  if (prependCommitRef.current || handoffOffset !== null) {
    virtualizer.shouldAdjustScrollPositionOnItemSizeChange = () => false;
  }
  useLayoutEffect(() => {
    if (handoffOffset === null || !scrollEl) return;
    needsViewportHandoffRef.current = false;
    // A pending index scroll belongs to the outgoing conversation.
    virtualizer.cancelScroll?.();
    if (!prependCommitRef.current)
      virtualizer.shouldAdjustScrollPositionOnItemSizeChange = undefined;
    if (handoffHasTarget) {
      const c = ctxRef.current;
      c.stopScroll();
      c.state.isAtBottom = false;
      c.state.escapedFromLock = true;
      scrollEl.scrollTop = handoffOffset;
    } else if (messageId) {
      const c = ctxRef.current;
      c.state.isAtBottom = true;
      c.state.escapedFromLock = false;
      scrollEl.scrollTop = handoffOffset;
      void c.scrollToBottom("instant");
    }
  }, [conversationId, handoffOffset, handoffHasTarget, messageId, scrollEl, virtualizer]);

  // A row mounted mid-scroll is only measured by its ResizeObserver, after the layout
  // has recorded its shift. Measuring it right after the commit corrects the scroll first.
  const measureRow = useCallback(
    (node: HTMLDivElement | null) => {
      virtualizer.measureElement(node);
      if (node === null) return;
      queueMicrotask(() => {
        const key = node.dataset.bubbleKey;
        if (!node.isConnected || key === undefined || virtualizer.itemSizeCache.has(key)) return;
        // The cached offset lags scroll writes until the next scroll event, and the
        // correction below writes an absolute position built from it.
        const scroller = virtualizer.scrollElement;
        if (scroller) virtualizer.scrollOffset = scroller.scrollTop;
        virtualizer.resizeItem(Number(node.dataset.index), node.getBoundingClientRect().height);
      });
    },
    [virtualizer],
  );

  // Latest bubbles/virtualizer read through refs so published callbacks keep a
  // stable identity across renders.
  const bubblesRef = useRef(bubbles);
  bubblesRef.current = bubbles;
  const virtualizerRef = useRef(virtualizer);
  virtualizerRef.current = virtualizer;
  // Where a row's top sits, by key, as the virtualizer currently measures it.
  const anchorStart = useCallback((key: string): number | undefined => {
    const index = bubblesRef.current.findIndex((bubble) => bubbleKey(bubble) === key);
    return index < 0 ? undefined : virtualizerRef.current.getOffsetForIndex(index, "start")?.[0];
  }, []);

  // Persist the item crossing the viewport top, not only a raw scrollTop.
  // Virtual row estimates can change while a conversation is hidden; the key
  // lets restoration follow the same bubble as those estimates settle.
  const hasBubbles = bubbles.length > 0;
  useEffect(() => {
    if (!scrollEl || !conversationId || !hasBubbles) return;
    const save = () => {
      if (storeConvId !== conversationId) return;
      const top = scrollEl.scrollTop;
      const bottom = scrollEl.scrollHeight - scrollEl.clientHeight;
      lastBottomPositionRef.current = bottom - top <= 2 ? { conversationId, top, bottom } : null;
      if (restoringRef.current === conversationId) return;
      if (bottom - top <= BOTTOM_EPSILON_PX) {
        const snapshot = { atBottom: true } as const;
        latestSnapshotRef.current = { conversationId, snapshot };
        rememberTranscriptView(conversationId, snapshot);
        return;
      }
      const anchor = virtualizerRef.current.getVirtualItemForOffset(top);
      const bubble = anchor ? bubblesRef.current[anchor.index] : undefined;
      const snapshot = captureTranscriptViewSnapshot({
        atBottom: false,
        scrollTop: top,
        anchor: anchor && bubble ? { key: bubbleKey(bubble), start: anchor.start } : undefined,
      });
      latestSnapshotRef.current = { conversationId, snapshot };
      rememberTranscriptView(conversationId, snapshot);
    };
    save();
    scrollEl.addEventListener("scroll", save, { passive: true });
    return () => {
      const latest = latestSnapshotRef.current;
      if (latest?.conversationId === conversationId) {
        rememberTranscriptView(conversationId, latest.snapshot);
      }
      scrollEl.removeEventListener("scroll", save);
    };
  }, [conversationId, scrollEl, storeConvId, hasBubbles]);

  // Restore only when the coherent deferred snapshot changes conversation.
  // Bottom mode is written synchronously before StickToBottom takes over.
  // Mid-scroll mode resolves the saved bubble through the virtualizer on every
  // frame, so estimate-to-measure corrections preserve its viewport position.
  useLayoutEffect(() => {
    if (!scrollEl || !conversationId || storeConvId !== conversationId || !hasBubbles || messageId)
      return;
    const c = ctxRef.current;
    const saved = transcriptViewCache.get(conversationId);
    restoringRef.current = conversationId;
    let frame = 0;
    let done = false;
    const finish = () => {
      if (done) return;
      done = true;
      if (restoringRef.current === conversationId) restoringRef.current = null;
      cancelAnimationFrame(frame);
    };

    if (!saved || saved.atBottom) {
      const pinBottom = () => {
        c.state.isAtBottom = true;
        c.state.escapedFromLock = false;
        scrollEl.scrollTop = Math.max(0, scrollEl.scrollHeight - scrollEl.clientHeight - 1);
        void c.scrollToBottom("instant");
      };
      pinBottom();
      // A measurement render before the scroll event can otherwise unmount the latest reply.
      if (virtualizerRef.current.scrollElement === scrollEl && !prependCommitRef.current)
        virtualizerRef.current.scrollOffset = scrollEl.scrollTop;
      // Runs after sibling layout effects (notably LatestTurnSpacer) but before
      // the browser's next paint.
      queueMicrotask(() => {
        if (!done && restoringRef.current === conversationId) pinBottom();
      });
      frame = requestAnimationFrame(() => {
        pinBottom();
        frame = requestAnimationFrame(finish);
      });
      return finish;
    }

    c.stopScroll();
    return pinUntilSettled(
      scrollEl,
      () => {
        scrollEl.scrollTop = resolveTranscriptViewOffset(saved, anchorStart);
      },
      () => restoringRef.current === conversationId,
      finish,
    );
  }, [conversationId, scrollEl, storeConvId, hasBubbles, messageId, anchorStart]);

  const scrollToItem = useCallback((itemId: string): boolean => {
    // A task marker can appear twice, so its newest occurrence wins.
    const index = bubbleIndexForItem(bubblesRef.current, itemId);
    if (index < 0) return false;
    const c = ctxRef.current;
    c.stopScroll();
    c.state.isAtBottom = false;
    c.state.escapedFromLock = true;
    virtualizerRef.current.scrollToIndex(index, { align: "center" });
    return true;
  }, []);

  const totalSize = virtualizer.getTotalSize();
  // Select the surviving row before windowing so the prepend measures the rows
  // around the reader, not a page at the old offset. A renamed bubble grew at
  // the top, so hold its bottom edge only when no unchanged row survives.
  let prependAnchor: { index: number; edge: "start" | "end"; offset: number } | undefined;
  const prevFirstKey = prevFirstKeyRef.current ?? fallbackRows[0]?.key;
  const wasScrollable =
    prependCommitRef.current && scrollEl && scrollEl.scrollHeight - scrollEl.clientHeight > 1;
  if (
    scrollEl &&
    prependCommitRef.current &&
    prevFirstKey !== undefined &&
    prevFirstKey !== firstBubbleKey
  ) {
    const prevSnapshot = fallbackRows.length > 0 ? fallbackRows : rowSnapshotRef.current;
    const indexByKey = new Map(bubbles.map((bubble, index) => [rowKey(bubble), index]));
    const survivors = prevSnapshot.filter((row) => indexByKey.has(row.key));
    const unrenamed = survivors.find((row) => !renamedRowKeysRef.current.has(row.key));
    const anchor = unrenamed ?? survivors[0];
    if (anchor) {
      const index = indexByKey.get(anchor.key)!;
      const edge = unrenamed ? "start" : "end";
      prependAnchor = { index, edge, offset: anchor[edge] };
      const estimated = virtualizer.measurementsCache[index];
      if (wasScrollable && estimated && estimated[edge] > anchor[edge]) {
        const maxOffset = Math.max(0, scrollMargin + totalSize - scrollEl.clientHeight);
        virtualizer.scrollOffset = Math.min(
          maxOffset,
          scrollEl.scrollTop + estimated[edge] - anchor[edge],
        );
      }
    }
  }
  const followingPrepend =
    prependAnchor &&
    wasScrollable &&
    !messageId &&
    ctx.state.isAtBottom &&
    scrollEl &&
    scrollEl.scrollTop > 0 &&
    scrollEl.scrollHeight - scrollEl.clientHeight - scrollEl.scrollTop <= 2;
  const virtualItems = virtualizer.getVirtualItems();
  const range = virtualizer.range;

  // The handoff offset comes from estimated heights. When the rows measure shorter than the
  // viewport the browser keeps scrollTop where it was and fires no scroll event, so the range
  // would stay at that estimated bottom and leave rows at the top of the viewport unmounted.
  const [, rerange] = useReducer((revision: number) => revision + 1, 0);
  useLayoutEffect(() => {
    if (!scrollEl || disableVirtualization) return;
    const offset = virtualizer.scrollOffset;
    if (offset === null || offset <= scrollEl.scrollTop) return;
    if (scrollEl.scrollHeight - scrollEl.clientHeight > 1) return;
    virtualizer.scrollOffset = scrollEl.scrollTop;
    rerange();
  }, [conversationId, totalSize, scrollEl, disableVirtualization, virtualizer]);

  // The user turn owning the viewport midpoint, from the virtualizer's model —
  // NOT the windowed DOM. `getVirtualItemForOffset` maps a scroll offset to a
  // bubble index across ALL items (mounted or not), so a turn whose row is
  // unmounted above OR below the viewport is still resolved correctly; the
  // active turn is the nearest user bubble at or before that index.
  const activeTurnId = useMemo(() => {
    const scrollOffset = virtualizer.scrollOffset;
    if (scrollOffset === null || bubbles.length === 0) return null;
    const viewport = scrollEl?.clientHeight ?? 0;
    const midItem = virtualizer.getVirtualItemForOffset(scrollOffset + viewport / 2);
    return activeTurnIdAtBubbleIndex(bubbles, midItem?.index ?? bubbles.length - 1);
    // `range` and `totalSize` are deps so the active turn recomputes as the
    // window scrolls and as measurements settle; `scrollOffset` alone isn't a
    // render trigger.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bubbles, scrollEl, range, totalSize, virtualizer]);

  // Snapshot mounted rows in list coordinates; the observer handles content above the list.
  const snapshotRows = (undelivered: boolean) =>
    virtualizer.getVirtualItems().flatMap((item) => {
      const bubble = bubbles[item.index];
      const isUndelivered = bubble?.kind === "user" && bubble.undelivered === true;
      if (isUndelivered !== undelivered || typeof item.key !== "string") return [];
      return [{ key: item.key, start: item.start, end: item.end }];
    });
  if (!prependCommitRef.current) {
    rowSnapshotRef.current = snapshotRows(false);
    undeliveredRowSnapshotRef.current = snapshotRows(true);
  }
  useLayoutEffect(() => {
    // react-virtual skips its mount-time measurement while the pane counts as
    // scrolling and leaves it to a ResizeObserver that fires after paint — so
    // rows a page lands mid-scroll would paint at the 280px estimate, then
    // snap. Measure them now instead (resizeItem has no such skip), along with
    // the renamed rows the page grew; with the prepend flag still set the
    // library adjusts nothing, the hold below works from real sizes, and the
    // re-render this queues lands before paint.
    const wrapper = wrapperRef.current;
    if (wrapper && prependCommitRef.current) {
      for (const node of wrapper.querySelectorAll<HTMLElement>("[data-index]")) {
        const key = node.dataset.bubbleKey;
        if (key === undefined) continue;
        if (virtualizer.itemSizeCache.has(key) && !renamedRowKeysRef.current.has(key)) continue;
        virtualizer.resizeItem(Number(node.dataset.index), node.getBoundingClientRect().height);
      }
      // A bottom pin or restore can run before the observer delivers the list's new offset.
      if (followingPrepend || (conversationId && restoringRef.current === conversationId))
        measureListOffsetRef.current?.(true);
    }
    prependCommitRef.current = false;
    virtualizer.shouldAdjustScrollPositionOnItemSizeChange = undefined;
    prevFirstKeyRef.current = firstBubbleKey;
    // The rows as measured in this commit, for the next prepend.
    rowSnapshotRef.current = snapshotRows(false);
    undeliveredRowSnapshotRef.current = snapshotRows(true);
    if (!scrollEl || !prependAnchor) return;
    const c = ctxRef.current;
    if (followingPrepend && c.state.isAtBottom) {
      c.state.escapedFromLock = false;
      c.state.scrollTop = Math.max(0, scrollEl.scrollHeight - scrollEl.clientHeight - 1);
      virtualizer.scrollOffset = scrollEl.scrollTop;
      return;
    }
    // A transcript too short to scroll fires no scroll event on wheel-up, so
    // nothing else has released the lock when the page makes it scrollable.
    c.stopScroll();
    c.state.isAtBottom = false;
    c.state.escapedFromLock = true;
    // Offsets are only rebuilt on the next read of the virtual items; read them
    // now so the anchor's offset reflects the sizes measured above. Read the raw
    // measurement — getOffsetForIndex is a scroll target and clamps to the
    // scrollable range, which on a transcript that only just outgrew its
    // viewport would shortchange the hold.
    virtualizer.getVirtualItems();
    const measured = virtualizer.measurementsCache[prependAnchor.index];
    if (measured === undefined) return;
    const delta = measured[prependAnchor.edge] - prependAnchor.offset;
    if (delta <= 0) return;
    // A transcript shorter than its viewport has no offset to hold yet.
    if (scrollEl.scrollHeight - scrollEl.clientHeight <= 1) return;
    // Write the offset through StickToBottom's state so it doesn't read the
    // write as a reader scroll.
    c.state.scrollTop = scrollEl.scrollTop + delta;
    if (wasScrollable) virtualizer.scrollOffset = scrollEl.scrollTop;
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [bubbles, scrollEl, virtualizer]);

  // Publish geometry (scroll handle, active turn, range nonce) up to the rail
  // and spacer. rangeNonce bumps on any mounted-range change so a windowed-out
  // spacer anchor that has remounted gets a fresh measure.
  const rangeNonce = (range?.startIndex ?? -1) * 100003 + (range?.endIndex ?? -1);
  useEffect(() => {
    onGeometryChange({ scrollToItem, activeTurnId, rangeNonce });
  }, [onGeometryChange, scrollToItem, activeTurnId, rangeNonce]);

  if (disableVirtualization) {
    // Same wrapper and keyed rows as the virtualized list, so mounted rows keep
    // their DOM nodes and the reader's selection survives into native find.
    return (
      <div className="flex w-full flex-col" style={{ rowGap: ROW_GAP_PX }}>
        {bubbles.map((bubble, index) => (
          <div key={rowKey(bubble)} className="relative">
            <BubbleView
              bubble={bubble}
              isLastAssistant={index === lastAssistantIndex}
              showsWorking={showsWorking && index === lastAssistantIndex}
              actionsPersistent={
                index === lastMessageIndex && bubble.kind === "assistant" && actionsPersist
              }
              recoveryDisabled={recoveryDisabled}
            />
          </div>
        ))}
      </div>
    );
  }

  // Rows stay in flow, padded to their virtual offsets: the browser resolves a
  // drag ending beside or between out-of-flow rows to the start of the list.
  const firstItem = virtualItems[0];
  const lastItem = virtualItems.at(-1);
  return (
    <div
      ref={wrapperRef}
      className="flex w-full flex-col"
      style={{
        rowGap: ROW_GAP_PX,
        paddingTop: firstItem ? firstItem.start - scrollMargin : 0,
        paddingBottom: lastItem ? totalSize - (lastItem.end - scrollMargin) : totalSize,
      }}
    >
      {virtualItems.map((item) => {
        const bubble = bubbles[item.index];
        if (!bubble) return null;
        return (
          <div
            key={rowKey(bubble)}
            data-index={item.index}
            data-bubble-key={rowKey(bubble)}
            ref={measureRow}
            className="relative"
          >
            <BubbleView
              bubble={bubble}
              isLastAssistant={item.index === lastAssistantIndex}
              showsWorking={showsWorking && item.index === lastAssistantIndex}
              actionsPersistent={
                item.index === lastMessageIndex && bubble.kind === "assistant" && actionsPersist
              }
              recoveryDisabled={recoveryDisabled}
            />
          </div>
        );
      })}
    </div>
  );
}

export const Transcript = memo(TranscriptImpl);

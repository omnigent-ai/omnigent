/**
 * Inbox page (``/inbox``) — every approval prompt waiting on the user,
 * across loaded sessions, rendered as actionable cards.
 *
 * Built entirely from existing primitives:
 *
 * - The shared sidebar caches carry
 *   `pending_elicitations_count` per row, kept live by the
 *   `WS /v1/sessions/updates` stream. Manual pagination grows the
 *   same caches used by the sidebar and its badge.
 * - Each session's snapshot (`GET /v1/sessions/{id}`) already replays
 *   the full pending `response.elicitation_request` event dicts; the
 *   per-session query key includes the row's count so a count change
 *   pushed over the socket refetches exactly that session.
 * - Cards are the same `ApprovalCard` the chat renders, with a local
 *   submit handler (the chat store is single-conversation, so the
 *   inbox posts the verdict itself via `approve()` — same endpoint).
 *
 * Alongside approvals the inbox lists unseen file comments — draft
 * comments other users left on session files (`useCommentInbox`),
 * each iconed with the author's avatar pill. A comment clears when
 * it's actually opened in the file browser — the FileViewer records
 * it in the client-side seen registry (`useSeenComments`) while the
 * comments panel is open on its file; the "Open file" link deep-links
 * to exactly that (`?file=` + `?comment=` auto-opens the panel).
 *
 * It also lists sessions with unseen agent output — the same read-state
 * behind the sidebar's unread dot — previewing the latest reply. Opening
 * the session or "Mark as read" clears a row. The card can also reply; a send
 * leaves the whole-second read baseline alone and lets the running turn hide it.
 *
 * Every kind renders as the same card: a one-line row (kind tile, label,
 * session title — preview, time, unread dot) that expands in place. All
 * items sort newest first under recency headers ("Just now", "Earlier
 * today", …). Only the newest approval starts expanded; manual toggles are
 * keyed by item, so they stick as new items arrive. Tabs narrow the list
 * to "Unread" (comments + unread sessions) or "Awaiting response"
 * (approvals); the pick persists per device. A menu beside the tabs holds
 * bulk actions: mark the loaded Done sessions read (with Undo) or decline the
 * loaded awaiting prompts after a confirmation.
 *
 * Deliberately NOT here: dismissing approvals and mentions — neither
 * exists as a server concept. Resolving (or the prompt timing out) is
 * what clears an approval.
 */

import type { AutomationFailure } from "@/lib/scheduledTasksApi";
import { describeRunFailure } from "@/lib/scheduleText";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useEffect, useId, useRef, useState, type ComponentProps, type ReactNode } from "react";
import { useQueries, useQueryClient } from "@tanstack/react-query";
import { toast } from "sonner";
import {
  AlertTriangleIcon,
  ArrowRightIcon,
  ArrowUpIcon,
  CheckIcon,
  ChevronDownIcon,
  CircleAlertIcon,
  CircleCheckIcon,
  EllipsisVerticalIcon,
  HandIcon,
  InboxIcon,
  LightbulbIcon,
  Loader2Icon,
  PlayIcon,
  SquarePenIcon,
  UnplugIcon,
  type LucideIcon,
} from "lucide-react";
import {
  PendingApprovalCard,
  useApprovalVerdicts,
  usePendingApprovalItems,
} from "@/components/approvals/pendingApprovals";
import { SuggestionMedia } from "@/components/inbox/SuggestionMedia";
import { useProactiveInbox } from "@/hooks/useProactiveInbox";
import { useProactiveAgentSettings } from "@/hooks/useProactiveAgentSettings";
import { FilePathAwareMessageResponse } from "@/components/blocks/ChatMarkdown";
import { ElicitationMessage } from "@/components/blocks/ElicitationMessage";
import { approvalActionSummary } from "@/lib/approvalSubject";
import { PageScroll } from "@/components/PageScroll";
import { Avatar, AvatarFallback } from "@/components/ui/avatar";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { HoverCard, HoverCardContent, HoverCardTrigger } from "@/components/ui/hover-card";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { Textarea } from "@/components/ui/textarea";
import { showToast } from "@/components/ui/toast";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { markCommentsSeen } from "@/hooks/useSeenComments";
import { useSidebarData } from "@/hooks/useSidebarData";
import {
  clearUnreadOverride,
  isConversationUnseen,
  markConversationRead,
  markConversationsRead,
  restoreReadState,
  useUnseenTick,
} from "@/hooks/useUnseenConversations";
import {
  collectUnreadInboxItems,
  groupInboxEntries,
  RESUME_INTERRUPTED_RUN_PROMPT,
  type CommentInboxItem,
  type InboxItem,
  interruptedRunKey,
  type InterruptedRunItem,
  type UnreadInboxItem,
} from "@/lib/inbox";
import { useMutedProjects } from "@/lib/sessionMute";
import {
  isInboxFilter,
  readInboxFilter,
  writeInboxFilter,
  type InboxFilter,
} from "@/lib/inboxFilterPreferences";
import { useAskUserQuestionDraftIds } from "@/lib/askUserQuestionDrafts";
import {
  isComposerAltNewlineKey,
  isComposerSendKey,
  readSubmitWithModEnter,
} from "@/lib/composerSendShortcutPreferences";
import { insertComposerText } from "@/lib/composerText";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { latestOutput } from "@/lib/lastAssistantText";
import { isEditorLevel } from "@/lib/permissionsApi";
import { randomUUID } from "@/lib/randomUUID";
import { describeSendFailure } from "@/lib/sendFailure";
import { newSessionLocation } from "@/lib/newSessionHandoff";
import {
  DISMISS_REASONS,
  listSuggestions,
  OPEN_SUGGESTION_STATUSES,
  PROACTIVE_AGENT_DISPLAY_NAME,
  PROACTIVE_INBOX_QUERY_ROOT,
  suggestionKindLabel,
  suggestionLinkTarget,
  suggestionPreview,
  unreadCountText,
  type Suggestion,
  type SuggestionUpdate,
} from "@/lib/proactiveInbox";
import { relativeTime } from "@/lib/relativeTime";
import { Link, useNavigate } from "@/lib/routing";
import { useOmnigentAnalytics } from "@/lib/analytics";
import { ApiError, HOST_OFFLINE_CODE, fetchSessionItemsPage, postEvent } from "@/lib/sessionsApi";
import { userColor, userInitials } from "@/lib/userBadge";
import { cn } from "@/lib/utils";
import { FileViewerContext } from "@/shell/FileViewerContext";
import type { Conversation } from "@/hooks/useConversations";
import { conversationDisplayLabel, getConversationAgentType } from "@/shell/sidebarNav";
import { InboxPaletteCommands } from "./inboxPaletteCommands";

/**
 * Per-session reply state; absent means idle. `retryStableId` names the failed
 * attempt for an untouched retry; `outputKey` and `rowStatus` are the row's
 * latest output and status at send time.
 */
type ReplyStatus =
  | { state: "sending" }
  | { state: "failed"; message: string; retryStableId: string }
  | { state: "sent"; outputKey: string | null; rowStatus: string | undefined };

// An answer saved in the reply's own `updated_at` second leaves the row
// unchanged, so the preview is refetched once after that second has passed.
const SAME_SECOND_RECHECK_MS = 2000;

// The server's hold message promises a resend the Inbox doesn't do.
const HOST_OFFLINE_REPLY_MESSAGE =
  "The host for this session is offline, so the reply wasn’t sent. Try again once it reconnects.";
const HOST_OFFLINE_RESUME_MESSAGE =
  "The host for this session is still offline, so the run can’t resume yet. Try again once it reconnects.";
const INTERRUPTED_RUN_PREVIEW = "The host disconnected before the agent finished.";
const INTERRUPTED_RUN_DETAIL =
  "The host disconnected while the agent was working, so the run stopped before it finished. Resume asks the agent to continue from where it left off.";
const INTERRUPTED_RUN_HOST_OFFLINE_DETAIL =
  "The host disconnected while the agent was working, so the run stopped before it finished. The host is still offline; resume once it reconnects.";

/** Per-interruption Resume state; absent means idle. `retryStableId` lets a retry dedupe. */
type ResumeStatus =
  { state: "sending" } | { state: "failed"; message: string; retryStableId: string };

const INBOX_TABS: { value: InboxFilter; label: string }[] = [
  { value: "all", label: "All" },
  { value: "unread", label: "Unread" },
  { value: "awaiting", label: "Awaiting response" },
  { value: "advisor", label: PROACTIVE_AGENT_DISPLAY_NAME },
];

const EMPTY_STATES: Record<InboxFilter, { title: string; body: string }> = {
  all: {
    title: "Nothing waiting on you",
    body: "When an agent replies or needs your input, or someone comments on a file, it will show up here.",
  },
  unread: {
    title: "You’re all caught up",
    body: "New agent replies and unseen file comments will show up here.",
  },
  awaiting: {
    title: "No approvals waiting",
    body: "When an agent needs your input, it will show up here.",
  },
  advisor: {
    title: `No suggestions from ${PROACTIVE_AGENT_DISPLAY_NAME}`,
    body: "Follow-ups, related information, and reminders about your recent work will show up here.",
  },
};

// Long enough to read a bulk count and reach Undo.
const MARK_READ_UNDO_DURATION_MS = 6000;
// The decline confirmation names this many prompts, then counts the rest.
const DECLINE_PREVIEW_ITEMS = 5;

// Enough trailing items to step past a tool call or two after the final reply.
const PREVIEW_SCAN_ITEMS = 12;
const UNREAD_ONLY = ["unread"] as const;
// "Mark all as read" lists at most this many pages of unread suggestions per click.
const MARK_ALL_SUGGESTION_PAGES = 20;
// A capped run, on either path; on the advisor tab it may have passed only other
// agents' items, so it says where it stopped rather than what is still unread.
const MARK_ALL_STOPPED_PARTWAY =
  "Stopped partway through your suggestions. Click Mark all as read again to continue.";
const PREVIEW_MAX_CHARS = 280;

/** One inbox card, tagged by kind, with the epoch-seconds time it sorts and groups by. */
export type InboxEntry =
  | { kind: "approval"; key: string; at: number; item: InboxItem }
  | { kind: "comment"; key: string; at: number; item: CommentInboxItem }
  | { kind: "unread"; key: string; at: number; item: UnreadInboxItem }
  | { kind: "automation"; key: string; at: number; item: AutomationFailure }
  | { kind: "interrupted"; key: string; at: number; item: InterruptedRunItem }
  | { kind: "suggestion"; key: string; at: number; item: Suggestion };

const TILE_TONES = {
  yellow: "bg-status-yellow/12 text-status-yellow",
  gray: "bg-status-gray/12 text-status-gray",
  red: "bg-status-red/12 text-status-red",
} as const;

// Compact action buttons inside an expanded card.
const OUTLINE_ACTION =
  "mobile-touch-target mobile-app:h-auto mobile-app:whitespace-normal rounded-md border-button-border bg-transparent text-ui text-muted-foreground hover:text-foreground";
const PRIMARY_ACTION =
  "mobile-touch-target mobile-app:h-auto mobile-app:whitespace-normal rounded-md bg-foreground text-ui text-card hover:bg-foreground/80 [&_svg]:text-card";

export function InboxPage() {
  const queryClient = useQueryClient();
  const { trackClick } = useOmnigentAnalytics();
  useEffect(() => {
    void queryClient.invalidateQueries({ queryKey: ["automation-inbox"] });
    void queryClient.invalidateQueries({ queryKey: [PROACTIVE_INBOX_QUERY_ROOT] });
  }, [queryClient]);
  const {
    inbox: conversationsQuery,
    // Server counts, not the answer overlay: a card answered here stays listed,
    // with its delivery state, until the server drops the prompt.
    serverInboxRows: allRows,
    comments: commentInbox,
    automationInbox,
    interruptedRuns,
    identityReady,
  } = useSidebarData();
  const navigate = useNavigate();
  const serverInfo = useServerInfo();
  const taskDetailsEnabled = isFeatureEnabled(serverInfo, "automations_v2");
  const [storedFilter, setFilter] = useState<InboxFilter>(readInboxFilter);
  const {
    available: advisorAvailable,
    settings: advisorSettings,
    query: advisorSettingsQuery,
  } = useProactiveAgentSettings();
  // The Omni Advisor tab exists only while the agent is on for the viewer. While
  // the settings are still loading it shows only where it was already selected,
  // so a viewer who turned the agent off never sees it appear and vanish.
  const advisorTab =
    advisorAvailable &&
    (advisorSettings?.enabled === true ||
      (advisorSettings === undefined && storedFilter === "advisor"));
  // The tab lists the agent's own items, which the settings identify; until
  // they arrive it is still assembling, and a failed first read is a failure
  // to show there. A failed refetch keeps the settings it had.
  const advisorSettingsPending = advisorAvailable && advisorSettingsQuery.isPending;
  const advisorSettingsFailed =
    advisorAvailable && advisorSettingsQuery.isError && advisorSettings === undefined;
  const filter: InboxFilter = storedFilter === "advisor" && !advisorTab ? "all" : storedFilter;
  const advisorOnly = filter === "advisor";
  const isAdvisorItem = (item: Suggestion) =>
    advisorSettings !== undefined && item.agentId === advisorSettings.agent_id;
  // The Unread tab pages through unread suggestions only, so an older unread
  // one is reachable behind newer read ones.
  const proactiveInbox = useProactiveInbox(
    identityReady,
    filter === "unread" ? UNREAD_ONLY : OPEN_SUGGESTION_STATUSES,
  );
  // Suggestions expanded while unread, kept on screen until collapsed even
  // though marking them read takes them out of the Unread list.
  const [pinnedSuggestions, setPinnedSuggestions] = useState<Record<string, Suggestion>>({});
  // Pins outlive the list they came from, so drop them once the agent is off.
  useEffect(() => {
    if (!proactiveInbox.enabled) setPinnedSuggestions({});
  }, [proactiveInbox.enabled]);
  // True while "Mark all as read" is still listing or marking suggestions.
  const [markingAll, setMarkingAll] = useState(false);
  // Prompts frozen when the decline confirmation opened; null while it's closed.
  const [declineTargets, setDeclineTargets] = useState<InboxItem[] | null>(null);
  // Manual expand/collapse toggles keyed by entry key. Anything not in
  // the map falls back to the default: expanded only for the newest
  // approval. Keying by id (not index) keeps a user's explicit toggles
  // stable when new items shift positions.
  const [expandedOverrides, setExpandedOverrides] = useState<Record<string, boolean>>({});
  // Keyed by session id at page level: a collapsed card unmounts its body,
  // and the draft must survive the toggle.
  const [replyDrafts, setReplyDrafts] = useState<Record<string, string>>({});
  const questionDraftIds = useAskUserQuestionDraftIds();
  const [replyStatuses, setReplyStatuses] = useState<Record<string, ReplyStatus>>({});
  const [resumeStatuses, setResumeStatuses] = useState<Record<string, ResumeStatus>>({});
  // ⌘K's Reply asks this session's reply field for focus once its card is expanded.
  const [replyFocus, setReplyFocus] = useState<{ sessionId: string; request: number } | null>(null);
  const [submitWithModEnter] = useState(readSubmitWithModEnter);
  const isMobileViewport = useIsMobileViewport();
  const preventsKeyboardSubmit = isMobileViewport;

  const { hasNextPage, isFetchingNextPage, fetchNextPage } = conversationsQuery;
  // One snapshot fetch per session that reports pending prompts (see `usePendingApprovalItems`);
  // persistent failures surface in the error banner below.
  const { items, snapshotQueries } = usePendingApprovalItems(allRows);

  // Subscribed to the read-state mirror so "Mark as read" (here or in the
  // sidebar) drops the row immediately instead of on the next list poll.
  useUnseenTick();
  useMutedProjects();
  // An interrupted run's card replaces its unread card.
  const unreadItems = collectUnreadInboxItems(
    allRows,
    isConversationUnseen,
    interruptedRuns.sessionIds,
  );
  const showApprovals = filter === "all" || filter === "awaiting";
  // Unread sessions, file comments, automation results, and interrupted runs.
  const showUnread = filter === "all" || filter === "unread";
  const showSuggestions = filter !== "awaiting";

  // Latest-output preview per unread session. `updated_at` in the key
  // refetches after a new turn; a failed fetch just leaves the row bare.
  const previewQueries = useQueries({
    queries: unreadItems.map(({ row }) => ({
      queryKey: ["inbox-unread-preview", row.id, row.updated_at],
      queryFn: async () => {
        const page = await fetchSessionItemsPage(row.id, { limit: PREVIEW_SCAN_ITEMS });
        return latestOutput(page.items, PREVIEW_MAX_CHARS) ?? null;
      },
      enabled: showUnread,
      staleTime: Infinity,
      retry: 1,
    })),
  });
  const previewBySession = new Map(unreadItems.map(({ row }, i) => [row.id, previewQueries[i]]));

  // Settle once the row hides, changes status, or loads new output; then
  // refetch, since the answer may share a cached second.
  const settledReplyIds = Object.entries(replyStatuses)
    .filter(([sessionId, status]) => {
      if (status.state !== "sent") return false;
      const index = unreadItems.findIndex(({ row }) => row.id === sessionId);
      if (index === -1) return true;
      const query = previewQueries[index];
      return (
        unreadItems[index]!.row.status !== status.rowStatus ||
        (query?.isPending === false &&
          !query.isError &&
          (query.data?.key ?? null) !== status.outputKey)
      );
    })
    .map(([sessionId]) => sessionId);
  const settledReplyKey = settledReplyIds.join("\n");
  useEffect(() => {
    if (!settledReplyKey) return;
    const settled = settledReplyKey.split("\n");
    for (const sessionId of settled) {
      void queryClient.invalidateQueries({ queryKey: ["inbox-unread-preview", sessionId] });
    }
    setReplyStatuses((prev) =>
      Object.fromEntries(
        Object.entries(prev).filter(([sessionId]) => !settled.includes(sessionId)),
      ),
    );
  }, [settledReplyKey, queryClient]);

  const visibleApprovals = showApprovals ? items : [];
  const visibleComments = showUnread ? commentInbox.items : [];
  const visibleUnread = showUnread ? unreadItems : [];
  const visibleAutomations = showUnread ? automationInbox.items : [];
  const visibleInterrupted = showUnread ? interruptedRuns.items : [];
  const listedSuggestionIds = new Set(proactiveInbox.items.map((item) => item.id));
  // Only the Unread list drops a suggestion once it is read; elsewhere a
  // dismissal or action hides the card at once.
  const pinned =
    filter === "unread"
      ? Object.values(pinnedSuggestions).filter((item) => !listedSuggestionIds.has(item.id))
      : [];
  const listedSuggestions = [...proactiveInbox.items, ...pinned];
  const visibleSuggestions =
    showSuggestions && proactiveInbox.enabled
      ? advisorOnly
        ? listedSuggestions.filter(isAdvisorItem)
        : listedSuggestions
      : [];
  const visibleCount =
    visibleApprovals.length +
    visibleComments.length +
    visibleUnread.length +
    visibleAutomations.length +
    visibleInterrupted.length +
    visibleSuggestions.length;
  const totalCount =
    items.length +
    commentInbox.items.length +
    unreadItems.length +
    automationInbox.items.length +
    interruptedRuns.items.length +
    proactiveInbox.items.length;
  const summary = [
    items.length > 0 && (items.length === 1 ? "1 approval" : `${items.length} approvals`),
    commentInbox.items.length > 0 &&
      (commentInbox.items.length === 1 ? "1 comment" : `${commentInbox.items.length} comments`),
    unreadItems.length > 0 && `${unreadItems.length} unread`,
    automationInbox.items.length > 0 &&
      (automationInbox.items.length === 1
        ? "1 failed automation"
        : `${automationInbox.items.length} failed automations`),
    interruptedRuns.items.length > 0 &&
      (interruptedRuns.items.length === 1
        ? "1 interrupted run"
        : `${interruptedRuns.items.length} interrupted runs`),
    // Count what is listed, like the other entries; the unread total is the
    // server's and can reach past the loaded pages.
    proactiveInbox.items.length > 0 &&
      `${proactiveInbox.items.length === 1 ? "1 suggestion" : `${proactiveInbox.items.length} suggestions`}${
        proactiveInbox.unreadCount > 0
          ? ` (${unreadCountText(proactiveInbox.unreadCount, proactiveInbox.unreadCountCapped)} unread)`
          : ""
      }`,
  ]
    .filter(Boolean)
    .join(" · ");
  const emptyState = EMPTY_STATES[filter];

  // "Mark all as read" covers what the current tab lists as unread; approvals
  // stay, since only an answer clears them. A session whose reply is still
  // sending stays too: its pending POST may hand the draft back.
  const unreadSuggestions = visibleSuggestions.filter((item) => item.status === "unread");
  const unreadSessionsToClear = visibleUnread.filter(
    ({ row }) => replyStatuses[row.id]?.state !== "sending",
  );
  // A run whose Resume is sending stays: a failed send hands it back.
  const interruptedToDismiss = visibleInterrupted.filter(
    (item) => resumeStatuses[interruptedRunKey(item)]?.state !== "sending",
  );
  // Outside the advisor tab the server's unread total covers what the tab
  // lists, so it also counts unread suggestions past the loaded pages.
  const unloadedUnreadSuggestions =
    showSuggestions && proactiveInbox.hasNextPage && !advisorOnly
      ? Math.max(0, proactiveInbox.unreadCount - unreadSuggestions.length)
      : 0;
  const markAllReadCount =
    visibleComments.length +
    unreadSessionsToClear.length +
    visibleAutomations.length +
    interruptedToDismiss.length +
    unreadSuggestions.length +
    unloadedUnreadSuggestions;
  // Tabs stay switchable while a click is still marking, but Awaiting response
  // lists only approvals, so it never offers the action.
  const showMarkAllRead = filter !== "awaiting" && (markAllReadCount > 0 || markingAll);
  const markSuggestionsRead = async () => {
    // The server marks across every page; on the advisor tab, only that agent's items.
    if (proactiveInbox.canMarkAllRead) {
      if (advisorOnly && advisorSettings === undefined) return;
      const outcome = await proactiveInbox.markAllRead(
        advisorOnly && advisorSettings ? advisorSettings.agent_id : null,
      );
      if (outcome === "failed") showToast("Couldn’t mark every suggestion as read. Try again.");
      else if (outcome === "partial") {
        showToast(MARK_ALL_STOPPED_PARTWAY);
      }
      return;
    }
    // Older servers mark one suggestion at a time, so list those past the loaded pages.
    const targets = new Set(unreadSuggestions.map((item) => item.id));
    let listingFailed = false;
    let listingCapped = false;
    if (showSuggestions && proactiveInbox.hasNextPage) {
      try {
        let cursor: string | null = null;
        for (let pages = 0; pages < MARK_ALL_SUGGESTION_PAGES; pages += 1) {
          // oxlint-disable-next-line no-await-in-loop -- Each page's cursor comes from the one before.
          const page = await listSuggestions(cursor, UNREAD_ONLY);
          for (const item of page.data) {
            if (!advisorOnly || isAdvisorItem(item)) targets.add(item.id);
          }
          cursor = page.nextCursor;
          if (cursor === null) break;
        }
        listingCapped = cursor !== null;
      } catch {
        listingFailed = true;
      }
    }
    let failures = 0;
    const onError = () => {
      failures += 1;
    };
    await Promise.all(
      [...targets].map((id) => proactiveInbox.update(id, { status: "read" }, { onError })),
    );
    if (failures > 0) {
      showToast(
        `Couldn’t mark ${failures === 1 ? "1 suggestion" : `${failures} suggestions`} as read. Try again.`,
      );
    } else if (listingFailed) {
      showToast("Couldn’t load every unread suggestion, so some are still unread. Try again.");
    } else if (listingCapped) {
      showToast(MARK_ALL_STOPPED_PARTWAY);
    }
  };
  const markAllRead = () => {
    const clearedKeys = new Set(unreadSessionsToClear.map(({ row }) => `unread:${row.id}`));
    const clearedSessions = new Set(unreadSessionsToClear.map(({ row }) => row.id));
    const keep = <T,>(state: Record<string, T>, cleared: Set<string>) =>
      Object.fromEntries(Object.entries(state).filter(([key]) => !cleared.has(key)));
    setExpandedOverrides((prev) => keep(prev, clearedKeys));
    setReplyDrafts((prev) => keep(prev, clearedSessions));
    setReplyStatuses((prev) => keep(prev, clearedSessions));
    for (const { row } of unreadSessionsToClear) markConversationRead(row.id, row.updated_at);
    markCommentsSeen(visibleComments.map(({ comment }) => comment.id));
    for (const item of visibleAutomations) automationInbox.markRead(item.runId);
    for (const item of interruptedToDismiss) dismissInterruptedRun(item);
    if (unreadSuggestions.length > 0 || (showSuggestions && proactiveInbox.hasNextPage)) {
      setMarkingAll(true);
      void markSuggestionsRead().finally(() => setMarkingAll(false));
    }
  };

  const groups = groupInboxEntries<InboxEntry>([
    ...visibleSuggestions.map((item) => ({
      kind: "suggestion" as const,
      key: `suggestion:${item.id}`,
      at: item.createdAt,
      item,
    })),
    ...visibleAutomations.map((item) => ({
      kind: "automation" as const,
      key: `automation:${item.runId}`,
      at: item.finishedAt ?? item.scheduledAt,
      item,
    })),
    ...visibleInterrupted.map((item) => ({
      kind: "interrupted" as const,
      key: `interrupted:${interruptedRunKey(item)}`,
      at: item.interruptedAt,
      item,
    })),
    ...visibleApprovals.map((item) => ({
      kind: "approval" as const,
      key: `approval:${item.elicitation.elicitationId}`,
      at: item.row.updated_at,
      item,
    })),
    ...visibleComments.map((item) => ({
      kind: "comment" as const,
      key: `comment:${item.comment.id}`,
      at: item.comment.created_at,
      item,
    })),
    ...visibleUnread.map((item) => ({
      kind: "unread" as const,
      key: `unread:${item.row.id}`,
      at: item.row.updated_at,
      item,
    })),
  ]);
  // The newest approval starts expanded, else the newest interrupted run, so its
  // Resume is one click away.
  const defaultExpandedKey = visibleApprovals[0]
    ? `approval:${visibleApprovals[0].elicitation.elicitationId}`
    : visibleInterrupted[0] && `interrupted:${interruptedRunKey(visibleInterrupted[0])}`;

  const snapshotVersionKey = snapshotQueries.map((q) => q.dataUpdatedAt ?? 0).join(",");
  const { verdictFor, failureFor, makeSubmit, submitVerdict } = useApprovalVerdicts(
    items,
    snapshotVersionKey,
  );

  // "Settled" gating for the empty state: while the session list is
  // still paging or ANY snapshot is in flight, an empty `items` only
  // means "not assembled yet" — showing "No approvals waiting" then
  // would be a lie. Failed snapshots also block the empty state (their
  // approvals exist, we just couldn't fetch them) and get a banner.
  const assembling =
    (!advisorOnly &&
      (conversationsQuery.isLoading ||
        isFetchingNextPage ||
        snapshotQueries.some((q) => q.isLoading) ||
        commentInbox.isLoading)) ||
    (showUnread && automationInbox.isLoading) ||
    (showSuggestions && (proactiveInbox.isLoading || (advisorOnly && advisorSettingsPending)));
  const failedSnapshots = snapshotQueries.filter((q) => q.isError);
  const failedSessionCount = advisorOnly
    ? 0
    : failedSnapshots.length +
      commentInbox.failedCount +
      Number(Boolean(conversationsQuery.isError));

  // Bulk actions leave a row with a reply sending or a typed draft alone, so no text is lost.
  const doneTargets = visibleUnread.filter(
    (item) =>
      item.kind === "done" &&
      replyStatuses[item.row.id]?.state !== "sending" &&
      !replyDrafts[item.row.id]?.trim(),
  );
  // A native prompt mid-delivery already carries a decision; its card only offers a retry.
  // A question with unsent answers stays for the user to finish.
  const declinable = visibleApprovals.filter(
    (item) =>
      // Read-only, as the card treats it: no edit access, or the server already refused (403).
      isEditorLevel(item.row.permission_level) &&
      failureFor(item)?.reason !== "forbidden" &&
      verdictFor(item) === undefined &&
      (item.elicitation.nativeDelivery?.state ?? "ready") === "ready" &&
      !questionDraftIds.has(item.elicitation.elicitationId),
  );

  // Clears exactly these sessions; Undo restores them, except one read again since.
  const markDoneRead = (sessions: UnreadInboxItem[]) => {
    const readState = markConversationsRead(
      sessions.map(({ row }) => ({ id: row.id, updatedAt: row.updated_at })),
    );
    // Like the per-row Mark as read: a later reply re-surfaces the row collapsed.
    const clearedKeys = new Set(sessions.map(({ row }) => `unread:${row.id}`));
    setExpandedOverrides((prev) =>
      Object.fromEntries(Object.entries(prev).filter(([key]) => !clearedKeys.has(key))),
    );
    const sessionIds = new Set(sessions.map(({ row }) => row.id));
    setReplyStatuses((prev) =>
      Object.fromEntries(Object.entries(prev).filter(([sessionId]) => !sessionIds.has(sessionId))),
    );
    if (readState.length === 0) return;
    toast(`Marked ${readState.length} as read`, {
      duration: MARK_READ_UNDO_DURATION_MS,
      action: {
        label: "Undo",
        onClick: () => restoreReadState(readState),
      },
      testId: "inbox-mark-read-toast",
    });
  };

  // Declines the confirmed prompts still open, using their current delivery attempt;
  // one answered meanwhile is skipped.
  const declineAll = (targets: InboxItem[]) => {
    const targetIds = new Set(targets.map(({ elicitation }) => elicitation.elicitationId));
    const submissions = declinable
      .filter(({ elicitation }) => targetIds.has(elicitation.elicitationId))
      .map((item) => {
        const { elicitationId, nativeDelivery } = item.elicitation;
        // Same attempt stamp the card adds to a native verdict.
        const meta = nativeDelivery
          ? { native_delivery_attempt: nativeDelivery.attempt }
          : undefined;
        return submitVerdict(item, elicitationId, "decline", undefined, meta);
      })
      .filter((submission) => submission !== undefined);
    if (submissions.length === 0) return;
    void Promise.all(submissions).then((results) => {
      showToast(describeDeclineResult(results.filter(Boolean).length, results.length));
    });
  };

  const chooseFilter = (value: InboxFilter) => {
    setFilter(value);
    writeInboxFilter(value);
  };
  const markUnreadRead = (entry: Extract<InboxEntry, { kind: "unread" }>) => {
    const sessionId = entry.item.row.id;
    // Drop the toggle so a later reply re-surfaces the row collapsed, and
    // the reply state so it can't come back stale with the row.
    setExpandedOverrides(({ [entry.key]: _cleared, ...rest }) => rest);
    setReplyDrafts(({ [sessionId]: _draft, ...rest }) => rest);
    setReplyStatuses(({ [sessionId]: _status, ...rest }) => rest);
    markConversationRead(sessionId, entry.item.row.updated_at);
  };
  /** Hide this interruption; a later one shows again. The session counts as read. */
  const dismissInterruptedRun = (item: InterruptedRunItem) => {
    setResumeStatuses(({ [interruptedRunKey(item)]: _status, ...rest }) => rest);
    interruptedRuns.dismiss(item);
    markConversationRead(item.row.id, item.row.updated_at);
  };
  const resumeInterruptedRun = (item: InterruptedRunItem) => {
    const sessionId = item.row.id;
    const statusKey = interruptedRunKey(item);
    const previous = resumeStatuses[statusKey];
    if (previous?.state === "sending") return;
    // An untouched retry reuses the failed id, so a send that did land runs once.
    const stableId =
      previous?.state === "failed" ? previous.retryStableId : randomUUID().replace(/-/g, "");
    const title = conversationDisplayLabel(item.row);
    setResumeStatuses((prev) => ({ ...prev, [statusKey]: { state: "sending" } }));
    void postEvent(
      sessionId,
      {
        type: "message",
        data: {
          role: "user",
          content: [{ type: "input_text", text: RESUME_INTERRUPTED_RUN_PROMPT }],
          stable_id: stableId,
        },
      },
      // An offline host would otherwise record a failed turn while the POST answers `queued`.
      { holdWhenHostOffline: true },
    ).then(
      (result) => {
        if (result.denied) {
          setResumeStatuses((prev) => ({
            ...prev,
            [statusKey]: {
              state: "failed",
              message: "A policy blocked this message.",
              retryStableId: stableId,
            },
          }));
          return;
        }
        dismissInterruptedRun(item);
        // Resuming is reading: undo only an explicit "Mark as unread".
        clearUnreadOverride(sessionId);
        void queryClient.invalidateQueries({ queryKey: ["conversations"] });
        showToast(`Resumed ${title}`);
      },
      (error: unknown) => {
        const message =
          error instanceof ApiError && error.code === HOST_OFFLINE_CODE
            ? HOST_OFFLINE_RESUME_MESSAGE
            : describeSendFailure(error).message;
        setResumeStatuses((prev) => ({
          ...prev,
          [statusKey]: { state: "failed", message, retryStableId: stableId },
        }));
      },
    );
  };
  const replyTo = (entry: Extract<InboxEntry, { kind: "unread" }>) => {
    setExpandedOverrides((prev) => ({ ...prev, [entry.key]: true }));
    setReplyFocus((prev) => ({ sessionId: entry.item.row.id, request: (prev?.request ?? 0) + 1 }));
  };

  const rowsById = new Map(allRows.map((row) => [row.id, row]));
  /** A sent reply whose answer hasn't arrived yet, which the card shows instead of its field. */
  const replyAwaitsAnswer = (sessionId: string) =>
    replyStatuses[sessionId]?.state === "sent" && !settledReplyIds.includes(sessionId);
  /** Whether an unread card shows its reply field: the card body and ⌘K's Reply both ask. */
  const showsReplyField = (sessionId: string, permissionLevel: number | null) =>
    // The server refuses user messages below edit access.
    isEditorLevel(permissionLevel) && !replyAwaitsAnswer(sessionId);
  const canReplyTo = (sessionId: string) => {
    const row = rowsById.get(sessionId);
    return row !== undefined && showsReplyField(sessionId, row.permission_level);
  };
  const renderEntry = (entry: InboxEntry) => {
    const expanded = expandedOverrides[entry.key] ?? entry.key === defaultExpandedKey;
    const onToggle = () => {
      trackClick(`inbox.${entry.kind}.toggle_expanded`, "button");
      setExpandedOverrides((prev) => ({ ...prev, [entry.key]: !expanded }));
    };
    if (entry.kind === "suggestion") {
      const { item } = entry;
      const unpin = () => setPinnedSuggestions(({ [item.id]: _pinned, ...rest }) => rest);
      // Keep expanded read suggestions visible on Unread until the server
      // accepts their resolution.
      const resolve = (change: SuggestionUpdate) =>
        void proactiveInbox.update(item.id, change).then((accepted) => {
          if (accepted) unpin();
        });
      const onToggleSuggestion = () => {
        if (!expanded && item.status === "unread") {
          setPinnedSuggestions((prev) => ({ ...prev, [item.id]: { ...item, status: "read" } }));
          proactiveInbox.update(item.id, { status: "read" });
        }
        if (expanded) unpin();
        onToggle();
      };
      const takeAction = (index: number) => {
        const action = item.actions[index];
        if (!action) return;
        resolve({ resolution: "action_taken", resolutionAction: index });
        // The user reviews and sends the prompt from the composer.
        navigate(newSessionLocation(action.prompt, []));
      };
      const fromAdvisor = isAdvisorItem(item);
      return (
        <InboxCard
          key={entry.key}
          testId="inbox-suggestion"
          dataKind={item.kind}
          tile={<KindTile icon={LightbulbIcon} tone="gray" />}
          kindLabel={
            fromAdvisor
              ? `${PROACTIVE_AGENT_DISPLAY_NAME} · ${suggestionKindLabel(item.kind)}`
              : suggestionKindLabel(item.kind)
          }
          title={item.title}
          preview={suggestionPreview(item.bodyMd)}
          at={entry.at}
          unread={item.status === "unread"}
          expanded={expanded}
          onToggle={onToggleSuggestion}
        >
          <p className="text-ui font-medium">{item.title}</p>
          {/* No session is open here, so file paths stay plain text. */}
          <FileViewerContext.Provider value={null}>
            <FilePathAwareMessageResponse>{item.bodyMd}</FilePathAwareMessageResponse>
          </FileViewerContext.Provider>
          <SuggestionMedia media={item.media} />
          <SuggestionLinks item={item} />
          {/* Omni Advisor runs in hidden sessions; any other agent's session is the source. */}
          {!fromAdvisor && (
            <SuggestionOrigin
              sessionId={item.sourceSessionId}
              row={rowsById.get(item.sourceSessionId)}
            />
          )}
          <InboxActions>
            <DropdownMenu>
              <DropdownMenuTrigger asChild>
                <Button
                  variant="outline"
                  size="xs"
                  className={OUTLINE_ACTION}
                  componentId="inbox.suggestion.dismiss"
                >
                  Dismiss <ChevronDownIcon className="size-3.5" />
                </Button>
              </DropdownMenuTrigger>
              <DropdownMenuContent align="end" className="min-w-52">
                {DISMISS_REASONS.map((reason) => (
                  <DropdownMenuItem
                    key={reason.resolution}
                    onSelect={() => {
                      trackClick(`inbox.suggestion.dismiss.${reason.resolution}`, "button");
                      resolve({ resolution: reason.resolution });
                    }}
                  >
                    {reason.label}
                  </DropdownMenuItem>
                ))}
              </DropdownMenuContent>
            </DropdownMenu>
            {item.actions.map((action, index) => (
              <Button
                // Agent actions are a fixed list per item; the label can repeat.
                // oxlint-disable-next-line react/no-array-index-key
                key={index}
                size="xs"
                className={index === 0 ? PRIMARY_ACTION : OUTLINE_ACTION}
                variant={index === 0 ? undefined : "outline"}
                onClick={() => takeAction(index)}
                componentId="inbox.suggestion.action"
              >
                {action.label}
              </Button>
            ))}
          </InboxActions>
        </InboxCard>
      );
    }
    if (entry.kind === "automation") {
      const { item } = entry;
      const failure = describeRunFailure(item.errorCode, "failed");
      const reason = failure.stage ? `${failure.stage} · ${failure.reason}` : failure.reason;
      return (
        <InboxCard
          key={entry.key}
          testId="inbox-automation-item"
          tile={<KindTile icon={AlertTriangleIcon} tone="red" />}
          kindLabel="Automation failed"
          title={item.taskName}
          preview={reason}
          at={entry.at}
          unread
          expanded={expanded}
          onToggle={onToggle}
        >
          <p className="text-ui font-medium">{item.taskName}</p>
          <p className="mt-2 text-ui text-muted-foreground">{reason}</p>
          <InboxActions>
            <Button asChild size="xs" className={PRIMARY_ACTION}>
              <Link
                to={taskDetailsEnabled ? `/tasks/${item.taskId}` : "/tasks"}
                componentId="inbox.automation.open"
              >
                Open automation <ArrowRightIcon className="size-3.5" />
              </Link>
            </Button>
            <Button
              variant="outline"
              size="xs"
              className={OUTLINE_ACTION}
              onClick={() => automationInbox.markRead(item.runId)}
              componentId="inbox.automation.mark_read"
            >
              <CheckIcon className="size-3.5" /> Mark as read
            </Button>
          </InboxActions>
        </InboxCard>
      );
    }
    const title = conversationDisplayLabel(entry.item.row);

    if (entry.kind === "interrupted") {
      const { item } = entry;
      const sessionId = item.row.id;
      const resumeStatus = resumeStatuses[interruptedRunKey(item)];
      const resuming = resumeStatus?.state === "sending";
      // The server refuses user messages below edit access.
      const canResume = isEditorLevel(item.row.permission_level);
      return (
        <InboxCard
          key={entry.key}
          testId="inbox-interrupted"
          tile={<KindTile icon={UnplugIcon} tone="red" />}
          kindLabel="Run interrupted"
          title={title}
          preview={INTERRUPTED_RUN_PREVIEW}
          at={entry.at}
          unread
          expanded={expanded}
          onToggle={onToggle}
        >
          <div>
            <SessionLine title={title} />
            <p className="mt-2 text-ui text-muted-foreground">
              {item.row.host_online === false
                ? INTERRUPTED_RUN_HOST_OFFLINE_DETAIL
                : INTERRUPTED_RUN_DETAIL}
            </p>
          </div>
          {resumeStatus?.state === "failed" && (
            <p role="alert" className="text-sm text-status-red">
              {resumeStatus.message}
            </p>
          )}
          <InboxActions>
            <Button
              variant="outline"
              size="xs"
              className={OUTLINE_ACTION}
              disabled={resuming}
              onClick={() => dismissInterruptedRun(item)}
              componentId="inbox.interrupted.dismiss"
            >
              <CheckIcon className="size-3.5" /> Dismiss
            </Button>
            <Button
              asChild
              variant={canResume ? "outline" : "default"}
              size="xs"
              className={canResume ? OUTLINE_ACTION : PRIMARY_ACTION}
            >
              <Link to={`/c/${sessionId}`} componentId="inbox.interrupted.open_session">
                Open session
                <ArrowRightIcon className="size-3.5" />
              </Link>
            </Button>
            {canResume && (
              <Button
                size="xs"
                className={PRIMARY_ACTION}
                disabled={resuming}
                onClick={() => resumeInterruptedRun(item)}
                componentId="inbox.interrupted.resume"
              >
                {resuming ? (
                  <Loader2Icon className="size-3.5 animate-spin" />
                ) : (
                  <PlayIcon className="size-3.5" />
                )}
                Resume
              </Button>
            )}
          </InboxActions>
        </InboxCard>
      );
    }

    if (entry.kind === "approval") {
      const { item } = entry;
      const verdict = verdictFor(item);
      // Same display mapping the sidebar uses: native-wrapper sessions read
      // "Claude Code" / "Codex", never the internal agent name. Hidden when
      // it would just repeat the title (untitled native sessions).
      const agentLabel = getConversationAgentType(item.row);
      return (
        <InboxCard
          key={entry.key}
          testId="inbox-item"
          tile={<KindTile icon={HandIcon} tone="yellow" />}
          kindLabel={approvalKindLabel(item)}
          title={title}
          preview={
            approvalActionSummary(item.elicitation) ??
            (item.elicitation.message ? (
              <ElicitationMessage message={item.elicitation.message} />
            ) : undefined)
          }
          at={entry.at}
          unread={false}
          expanded={expanded}
          onToggle={onToggle}
        >
          <SessionLine title={title} detail={agentLabel !== title ? agentLabel : undefined} />
          <PendingApprovalCard
            item={item}
            verdict={verdict}
            sendFailure={failureFor(item)}
            onSubmit={makeSubmit(item)}
            className="border-0 bg-transparent p-0"
          />
          <InboxActions>
            <Button asChild variant="outline" size="xs" className={OUTLINE_ACTION}>
              <Link to={`/c/${item.row.id}`} componentId="inbox.approval.open_session">
                Open session
                <ArrowRightIcon className="size-3.5" />
              </Link>
            </Button>
          </InboxActions>
        </InboxCard>
      );
    }

    if (entry.kind === "comment") {
      const { comment } = entry.item;
      // Single-user mode stores no author; mirror CommentsPanel's "You"
      // fallback (the only human in that mode is the viewer).
      const author = comment.created_by ?? "You";
      return (
        <InboxCard
          key={entry.key}
          testId="inbox-comment"
          tile={
            // The author's avatar pill (same deterministic initials + color
            // as presence circles) says who left it at a glance.
            <Avatar>
              <AvatarFallback
                className="font-medium text-white"
                style={{ backgroundColor: userColor(author) }}
              >
                {userInitials(author)}
              </AvatarFallback>
            </Avatar>
          }
          kindLabel="Comment"
          title={title}
          preview={`${author}: ${comment.body}`}
          at={entry.at}
          unread
          expanded={expanded}
          onToggle={onToggle}
        >
          <div>
            <SessionLine title={title} />
            <p className="mt-2 text-sm text-muted-foreground">
              <span className="text-foreground">{author}</span> commented on{" "}
              <span className="font-mono">{comment.path}</span>
            </p>
            {comment.anchor_content && (
              <p className="mt-1 truncate font-mono text-sm text-muted-foreground">
                {comment.anchor_content.trim()}
              </p>
            )}
            <p className="mt-2 text-ui font-medium break-words whitespace-pre-wrap">
              {comment.body}
            </p>
          </div>
          <InboxActions>
            <Button asChild size="xs" className={PRIMARY_ACTION}>
              {/* Deep-link into the file browser with this comment selected —
                  opening it there marks it seen, which clears this item. */}
              <Link
                to={
                  comment.anchor_metadata
                    ? `/c/${entry.item.row.id}`
                    : `/c/${entry.item.row.id}?file=${encodeURIComponent(comment.path)}&comment=${encodeURIComponent(comment.id)}`
                }
                componentId="inbox.comment.open_file"
              >
                {comment.anchor_metadata ? "Open session" : "Open file"}
                <ArrowRightIcon className="size-3.5" />
              </Link>
            </Button>
          </InboxActions>
        </InboxCard>
      );
    }

    const { item } = entry;
    const sessionId = item.row.id;
    const isError = item.kind === "error";
    const previewQuery = previewBySession.get(sessionId);
    const output = previewQuery?.data ?? undefined;
    const preview = output?.preview;
    const markRead = () => markUnreadRead(entry);
    const replyDraft = replyDrafts[sessionId] ?? "";
    const replyStatus = replyStatuses[sessionId];
    const replySending = replyStatus?.state === "sending";
    const replyAwaitingAnswer = replyAwaitsAnswer(sessionId);
    // A send records the current output to tell the agent's answer from it, so
    // only a loaded preview will do; a failed fetch leaves no baseline.
    const previewReady = previewQuery?.isSuccess === true;
    const showReplyField = showsReplyField(sessionId, item.row.permission_level);
    const sendIsPrimary = showReplyField && replyDraft.trim() !== "";
    const sendReply = () => {
      if (!replyDraft.trim() || replySending || !previewReady) return;
      // One telemetry point for both the button and the keyboard shortcut.
      trackClick("inbox.unread.reply", "button");
      // Like the composer: an untouched retry reuses the failed id; editing drops it.
      const retriesFailedSend = replyStatus?.state === "failed";
      const stableId = retriesFailedSend
        ? replyStatus.retryStableId
        : randomUUID().replace(/-/g, "");
      const outputKey = output?.key ?? null;
      const rowStatus = item.row.status;
      setReplyStatuses((prev) => ({ ...prev, [sessionId]: { state: "sending" } }));
      void postEvent(
        sessionId,
        {
          type: "message",
          data: {
            role: "user",
            content: [{ type: "input_text", text: replyDraft }],
            stable_id: stableId,
          },
        },
        // Otherwise an offline host gets a failed turn recorded while the
        // POST still answers `queued`, and the reply would read as sent.
        { holdWhenHostOffline: true },
      ).then(
        (result) => {
          if (result.denied) {
            setReplyStatuses((prev) => ({
              ...prev,
              [sessionId]: {
                state: "failed",
                message: "A policy blocked this reply.",
                retryStableId: stableId,
              },
            }));
            return;
          }
          setReplyDrafts(({ [sessionId]: _sent, ...rest }) => rest);
          // A retry may or may not start a turn (the server dedupes one that
          // already ran), so it gets no note that might never settle.
          setReplyStatuses(({ [sessionId]: _previous, ...rest }) =>
            retriesFailedSend
              ? rest
              : { ...rest, [sessionId]: { state: "sent", outputKey, rowStatus } },
          );
          // Replying is reading: undo only an explicit "Mark as unread".
          clearUnreadOverride(sessionId);
          void queryClient.invalidateQueries({ queryKey: ["conversations"] });
          setTimeout(() => {
            void queryClient.invalidateQueries({ queryKey: ["inbox-unread-preview", sessionId] });
          }, SAME_SECOND_RECHECK_MS);
          showToast(`Reply sent to ${title}`);
        },
        (error: unknown) => {
          // Keep the draft so the user can retry or open the session instead.
          const message =
            error instanceof ApiError && error.code === HOST_OFFLINE_CODE
              ? HOST_OFFLINE_REPLY_MESSAGE
              : describeSendFailure(error).message;
          setReplyStatuses((prev) => ({
            ...prev,
            [sessionId]: { state: "failed", message, retryStableId: stableId },
          }));
        },
      );
    };
    return (
      <InboxCard
        key={entry.key}
        testId="inbox-unread"
        dataKind={item.kind}
        tile={
          <KindTile
            icon={isError ? CircleAlertIcon : CircleCheckIcon}
            tone={isError ? "red" : "gray"}
          />
        }
        kindLabel={isError ? "Error" : "Done"}
        title={title}
        preview={preview}
        at={entry.at}
        unread
        expanded={expanded}
        onToggle={onToggle}
      >
        <div>
          <SessionLine title={title} />
          {preview && <LatestOutputPreview preview={preview} fullText={output?.fullText} />}
        </div>
        {replyAwaitingAnswer && (
          <p role="status" className="flex items-center gap-1.5 text-sm text-muted-foreground">
            <CheckIcon aria-hidden className="size-3.5 shrink-0" />
            Reply sent. The agent’s answer will show up here.
          </p>
        )}
        {showReplyField && (
          <InboxReplyField
            label={`Reply to ${title}`}
            value={replyDraft}
            onChange={(value) => {
              setReplyDrafts((prev) => ({ ...prev, [sessionId]: value }));
              setReplyStatuses(({ [sessionId]: _stale, ...rest }) => rest);
            }}
            onSubmit={sendReply}
            sending={replySending}
            error={replyStatus?.state === "failed" ? replyStatus.message : undefined}
            submitWithModEnter={submitWithModEnter}
            preventsKeyboardSubmit={preventsKeyboardSubmit}
            focusRequest={replyFocus?.sessionId === sessionId ? replyFocus.request : undefined}
            onFocusHandled={() => setReplyFocus(null)}
          />
        )}
        {showReplyField && previewQuery?.isError && (
          <p className="text-sm text-muted-foreground">
            Couldn’t load the latest reply, so replying here is paused. Open the session to reply.
          </p>
        )}
        <InboxActions>
          <Button
            variant="outline"
            size="xs"
            className={OUTLINE_ACTION}
            disabled={replySending}
            onClick={markRead}
            componentId="inbox.unread.mark_read"
          >
            <CheckIcon className="size-3.5" />
            Mark as read
          </Button>
          {/* One live primary action: Send once there's a draft, else Open session. */}
          <Button
            asChild
            variant={sendIsPrimary ? "outline" : "default"}
            size="xs"
            className={cn(
              sendIsPrimary ? OUTLINE_ACTION : PRIMARY_ACTION,
              "aria-disabled:pointer-events-none aria-disabled:opacity-50",
            )}
          >
            {/* Opening is reading; mark it here because chat keeps an explicit
                unread override. Locked while a reply sends. */}
            <Link
              to={`/c/${sessionId}`}
              aria-disabled={replySending}
              onClick={(event) => {
                if (replySending) {
                  event.preventDefault();
                  return;
                }
                markRead();
              }}
              componentId="inbox.unread.open_session"
            >
              Open session
              <ArrowRightIcon className="size-3.5" />
            </Link>
          </Button>
          {showReplyField && (
            <Button
              variant={sendIsPrimary ? "default" : "outline"}
              size="xs"
              className={sendIsPrimary ? PRIMARY_ACTION : OUTLINE_ACTION}
              disabled={!replyDraft.trim() || replySending || !previewReady}
              onClick={sendReply}
            >
              {replySending ? (
                <Loader2Icon className="size-3.5 animate-spin" />
              ) : (
                <ArrowUpIcon className="size-3.5" />
              )}
              Send
            </Button>
          )}
        </InboxActions>
      </InboxCard>
    );
  };

  return (
    <PageScroll maxWidthClassName="max-w-[960px]" contentClassName="px-4 md:px-10">
      <div className="mb-4 flex items-center gap-3">
        <h1 className="text-2xl font-normal">Inbox</h1>
        {totalCount > 0 && (
          <span
            title={summary}
            className="rounded-full bg-foreground px-2 py-0.5 text-sm font-medium text-card"
          >
            <span aria-hidden>{totalCount}</span>
            <span className="sr-only">{summary}</span>
          </span>
        )}
        {showMarkAllRead && (
          <Button
            variant="outline"
            size="xs"
            className={`ml-auto ${OUTLINE_ACTION}`}
            disabled={markingAll}
            onClick={markAllRead}
            componentId="inbox.mark_all_read"
            data-testid="inbox-mark-all-read"
          >
            <CheckIcon className="size-3.5" /> Mark all as read
          </Button>
        )}
      </div>

      <div className="mb-4 flex flex-wrap items-center gap-2">
        <Tabs
          value={filter}
          onValueChange={(value) => {
            if (isInboxFilter(value)) chooseFilter(value);
          }}
          componentId="inbox.filter"
        >
          <TabsList
            variant="pill"
            aria-label="Inbox filter"
            className="gap-1 mobile-app:max-w-full mobile-app:flex-wrap mobile-app:justify-start"
          >
            {INBOX_TABS.filter(({ value }) => value !== "advisor" || advisorTab).map(
              ({ value, label }) => (
                <TabsTrigger
                  key={value}
                  value={value}
                  // The list is not rendered as tab panels, so no panel id exists to point at.
                  aria-controls={undefined}
                  className="h-7 mobile-touch-target mobile-app:h-auto flex-none mobile-app:whitespace-normal px-3 text-foreground/70"
                >
                  {label}
                </TabsTrigger>
              ),
            )}
          </TabsList>
        </Tabs>
        <InboxBulkActions
          showRead={showUnread}
          doneCount={doneTargets.length}
          showDecline={showApprovals}
          declineCount={declinable.length}
          loadedOnly={hasNextPage}
          onMarkDoneRead={() => markDoneRead(doneTargets)}
          onDecline={() => setDeclineTargets(declinable)}
        />
      </div>

      {failedSessionCount > 0 && (
        <div
          data-testid="inbox-load-error"
          className="mb-4 flex items-center gap-2 rounded-lg border border-destructive/30 bg-destructive/5 px-3 py-2 text-ui"
        >
          <AlertTriangleIcon className="size-4 shrink-0 text-destructive" />
          <span className="flex-1">
            Couldn’t load inbox items from {failedSessionCount}{" "}
            {failedSessionCount === 1 ? "session" : "sessions"}.
          </span>
          <Button
            variant="outline"
            size="sm"
            onClick={() => {
              failedSnapshots.forEach((q) => void q.refetch());
              commentInbox.retryFailed();
              if (conversationsQuery.isError) void conversationsQuery.refetch?.();
            }}
            componentId="inbox.retry"
          >
            Retry
          </Button>
        </div>
      )}

      {advisorOnly && advisorSettingsFailed && (
        <div role="alert" className="mb-4 flex items-center gap-2 text-ui text-destructive">
          Couldn’t load {PROACTIVE_AGENT_DISPLAY_NAME} settings, so its suggestions are not shown.
          <Button
            variant="outline"
            size="sm"
            onClick={() => void advisorSettingsQuery.refetch()}
            componentId="inbox.retry_advisor_settings"
          >
            Retry settings
          </Button>
        </div>
      )}

      {showSuggestions && proactiveInbox.isError && (
        <div role="alert" className="mb-4 flex items-center gap-2 text-ui text-destructive">
          Couldn’t load suggestions.
          <Button
            variant="outline"
            size="sm"
            onClick={() => void proactiveInbox.refetch()}
            componentId="inbox.retry_suggestions"
          >
            Retry suggestions
          </Button>
        </div>
      )}

      {showUnread && automationInbox.isError && (
        <div role="alert" className="mb-4 flex items-center gap-2 text-ui text-destructive">
          Couldn’t load automation failures.
          <Button
            variant="outline"
            size="sm"
            onClick={() => void automationInbox.refetch()}
            componentId="inbox.retry_automations"
          >
            Retry automations
          </Button>
        </div>
      )}

      {assembling && visibleCount === 0 && (
        <div className="flex items-center gap-2 py-12 text-ui text-muted-foreground">
          <Loader2Icon className="size-4 animate-spin" />
          Loading inbox…
        </div>
      )}

      {!assembling &&
        failedSessionCount === 0 &&
        !(showUnread && automationInbox.isError) &&
        !(advisorOnly && advisorSettingsFailed) &&
        !(showSuggestions && proactiveInbox.isError) &&
        visibleCount === 0 && (
          <div className="flex flex-col items-center gap-2 py-16 text-center">
            <InboxIcon className="size-8 text-muted-foreground/50" />
            <p className="text-ui font-medium">
              {(!advisorOnly && hasNextPage) ||
              (showUnread && automationInbox.hasNextPage) ||
              (showSuggestions && proactiveInbox.hasNextPage)
                ? "Nothing waiting in the loaded items"
                : emptyState.title}
            </p>
            <p className="text-sm text-muted-foreground">{emptyState.body}</p>
          </div>
        )}

      <div className="flex flex-col gap-4">
        {groups.map((group) => (
          <section key={group.label} aria-label={group.label} className="flex flex-col gap-2">
            <h2 className="px-3 py-1.5 text-sm font-normal text-muted-foreground">{group.label}</h2>
            {group.entries.map(renderEntry)}
          </section>
        ))}
        {assembling && visibleCount > 0 && (
          <div className="flex items-center gap-2 py-2 text-sm text-muted-foreground">
            <Loader2Icon className="size-3.5 animate-spin" />
            Checking remaining sessions…
          </div>
        )}
      </div>
      {!advisorOnly && hasNextPage && (
        <Button
          variant="outline"
          disabled={conversationsQuery.isFetching}
          onClick={() => void fetchNextPage()}
          componentId="inbox.load_more"
          className="mt-4"
        >
          {isFetchingNextPage ? "Loading…" : "Load more sessions"}
        </Button>
      )}
      {showSuggestions && proactiveInbox.hasNextPage && (
        <Button
          variant="outline"
          disabled={proactiveInbox.isFetchingNextPage}
          onClick={() => void proactiveInbox.fetchNextPage()}
          componentId="inbox.load_more_suggestions"
          className="mt-4"
        >
          {proactiveInbox.isFetchingNextPage ? "Loading…" : "Load more suggestions"}
        </Button>
      )}
      {showUnread && automationInbox.hasNextPage && (
        <Button
          variant="outline"
          disabled={automationInbox.isFetching}
          onClick={() => void automationInbox.fetchNextPage()}
          componentId="inbox.load_more_automations"
          className="mt-4"
        >
          {automationInbox.isFetchingNextPage ? "Loading…" : "Check more automations"}
        </Button>
      )}
      {isFeatureEnabled(serverInfo, "quick_pick_palette") && (
        <InboxPaletteCommands
          filter={filter}
          tabs={INBOX_TABS.filter(({ value }) => value !== "advisor" || advisorTab)}
          entries={groups.flatMap((group) => group.entries)}
          taskDetailsEnabled={taskDetailsEnabled}
          replySending={(sessionId) => replyStatuses[sessionId]?.state === "sending"}
          canReply={canReplyTo}
          resumeSending={(item) => resumeStatuses[interruptedRunKey(item)]?.state === "sending"}
          handlers={{
            chooseFilter,
            navigate,
            markUnreadRead,
            markAutomationRead: automationInbox.markRead,
            dismissInterruptedRun,
            replyTo,
          }}
        />
      )}
      <Dialog
        open={declineTargets !== null}
        onOpenChange={(open) => {
          if (!open) setDeclineTargets(null);
        }}
      >
        {declineTargets && (
          <DialogContent className="sm:max-w-md">
            <DialogHeader>
              <DialogTitle>
                Decline {declineTargets.length} {awaitingNoun(declineTargets.length)}?
              </DialogTitle>
              <DialogDescription>
                Each agent is told you declined. This can’t be undone.
                {hasNextPage && " Only loaded items are included."}
              </DialogDescription>
            </DialogHeader>
            <ul className="flex flex-col gap-1 text-ui">
              {declineTargets.slice(0, DECLINE_PREVIEW_ITEMS).map((item) => (
                <li key={item.elicitation.elicitationId} className="truncate">
                  <span className="font-medium">{conversationDisplayLabel(item.row)}</span>
                  <span className="text-muted-foreground"> · {approvalKindLabel(item)}</span>
                </li>
              ))}
              {declineTargets.length > DECLINE_PREVIEW_ITEMS && (
                <li className="text-muted-foreground">
                  and {declineTargets.length - DECLINE_PREVIEW_ITEMS} more
                </li>
              )}
            </ul>
            <DialogFooter className="border-t-0 bg-transparent">
              <Button type="button" variant="ghost" onClick={() => setDeclineTargets(null)}>
                Cancel
              </Button>
              <Button
                type="button"
                variant="destructive"
                onClick={() => {
                  setDeclineTargets(null);
                  declineAll(declineTargets);
                }}
                componentId="inbox.bulk.decline_confirm"
              >
                Decline {declineTargets.length}
              </Button>
            </DialogFooter>
          </DialogContent>
        )}
      </Dialog>
    </PageScroll>
  );
}

function approvalKindLabel(item: InboxItem): string {
  return item.elicitation.askUserQuestion ? "Question" : "Approval needed";
}

function awaitingNoun(count: number): string {
  return count === 1 ? "awaiting response" : "awaiting responses";
}

/** `1 completed session` / `5 completed sessions`. */
function countOf(count: number, one: string, many: string): string {
  return `${count} ${count === 1 ? one : many}`;
}

/** The toast after a bulk decline; failed prompts roll back to their cards. */
export function describeDeclineResult(declined: number, total: number): string {
  if (declined === total) return `Declined ${total} ${awaitingNoun(total)}`;
  if (declined === 0) {
    return total === 1
      ? "Couldn’t decline the awaiting response. It’s still listed."
      : "Couldn’t decline the awaiting responses. They’re still listed.";
  }
  const failed = total - declined;
  return `Declined ${declined} of ${total} awaiting responses. ${failed} couldn’t be declined and ${failed === 1 ? "is" : "are"} still listed.`;
}

/**
 * The tab row's bulk actions in one overflow menu, each counting the loaded
 * items it acts on. Mark-read clears Done sessions only; the header's Mark all
 * as read covers the rest.
 */
function InboxBulkActions({
  showRead,
  doneCount,
  showDecline,
  declineCount,
  loadedOnly,
  onMarkDoneRead,
  onDecline,
}: {
  /** The tab lists unread sessions. */
  showRead: boolean;
  doneCount: number;
  /** The tab lists awaiting responses. */
  showDecline: boolean;
  /** Prompts bulk decline would answer; one session can have several. */
  declineCount: number;
  /** More items exist than are loaded, so the counts cover only part of the tab. */
  loadedOnly: boolean;
  onMarkDoneRead: () => void;
  onDecline: () => void;
}) {
  const { trackClick } = useOmnigentAnalytics();
  const showReadItem = showRead && doneCount > 0;
  const showDeclineItem = showDecline && declineCount > 0;
  if (!showReadItem && !showDeclineItem) return null;
  const select = (componentId: string, action: () => void) => () => {
    trackClick(componentId, "button");
    action();
  };
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button
          variant="ghost"
          size="icon-sm"
          aria-label="Inbox bulk actions"
          title="Inbox bulk actions"
          className="ml-auto shrink-0 mobile-touch-target"
          componentId="inbox.bulk.menu"
        >
          <EllipsisVerticalIcon />
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent align="end" className="max-w-72">
        {loadedOnly && <DropdownMenuLabel>Loaded items only</DropdownMenuLabel>}
        {showReadItem && (
          <BulkMenuItem
            label="Mark done as read"
            detail={countOf(doneCount, "completed session", "completed sessions")}
            onSelect={select("inbox.bulk.mark_done_read", onMarkDoneRead)}
          />
        )}
        {showReadItem && showDeclineItem && <DropdownMenuSeparator />}
        {showDeclineItem && (
          <BulkMenuItem
            variant="destructive"
            label="Decline awaiting responses"
            detail={countOf(declineCount, "request waiting on you", "requests waiting on you")}
            onSelect={select("inbox.bulk.decline", onDecline)}
          />
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  );
}

/** A bulk menu item: what it does, then what it covers. */
function BulkMenuItem({
  label,
  detail,
  ...props
}: { label: string; detail: string } & ComponentProps<typeof DropdownMenuItem>) {
  return (
    <DropdownMenuItem className="mobile-touch-target flex-col items-start gap-0" {...props}>
      <span>{label}</span>
      <span className="text-sm text-muted-foreground">{detail}</span>
    </DropdownMenuItem>
  );
}

/**
 * The shared inbox card. Collapsed, it is one row: kind tile, kind label,
 * session title — preview, time, and the unread dot. The row toggles an
 * expanded card that drops the inline title and shows `children` below.
 */
function InboxCard({
  testId,
  dataKind,
  tile,
  kindLabel,
  title,
  preview,
  at,
  unread,
  expanded,
  onToggle,
  children,
}: {
  testId: string;
  dataKind?: string;
  tile: ReactNode;
  kindLabel: string;
  title: string;
  preview: ReactNode;
  /** Epoch seconds. */
  at: number;
  unread: boolean;
  expanded: boolean;
  onToggle: () => void;
  children: ReactNode;
}) {
  return (
    <div
      data-testid={testId}
      data-kind={dataKind}
      data-expanded={expanded}
      className={cn(
        "overflow-hidden border border-border transition-[border-radius]",
        expanded ? "rounded-2xl bg-card shadow-lg" : "rounded-xl bg-transparent",
      )}
    >
      <button
        type="button"
        aria-expanded={expanded}
        onClick={onToggle}
        className="flex w-full cursor-pointer items-center gap-3.5 p-2 text-left"
      >
        <span className="shrink-0">{tile}</span>
        <span
          className={cn(
            // The tile already signals the kind, so narrow screens drop the
            // label column to keep room for the title; it stays in the name.
            "w-[140px] shrink-0 truncate text-ui max-sm:sr-only sm:block",
            expanded ? "text-foreground" : "text-muted-foreground",
          )}
        >
          {kindLabel}
        </span>
        {expanded ? (
          // The expanded row drops its inline title; the name still needs it to identify the row.
          <span className="flex-1">
            <span className="sr-only">{title}</span>
          </span>
        ) : (
          <span className="min-w-0 flex-1 truncate text-ui">
            <span className="font-medium">{title}</span>
            {preview && <span className="text-muted-foreground"> — {preview}</span>}
          </span>
        )}
        <span className="min-w-8 shrink-0 text-right text-sm text-muted-foreground">
          {/* Server timestamps are epoch seconds; relativeTime takes ms. */}
          {relativeTime(at * 1000)}
        </span>
        {unread ? (
          <span
            role="img"
            aria-label="Unread"
            className="size-1.5 shrink-0 rounded-full bg-foreground"
          />
        ) : (
          <span aria-hidden className="w-1.5 shrink-0" />
        )}
      </button>
      {expanded && <div className="flex flex-col gap-3 pr-4 pb-4 pl-[58px]">{children}</div>}
    </div>
  );
}

function KindTile({ icon: Icon, tone }: { icon: LucideIcon; tone: keyof typeof TILE_TONES }) {
  return (
    <span className={cn("flex size-8 items-center justify-center rounded-lg", TILE_TONES[tone])}>
      <Icon aria-hidden className="size-4" />
    </span>
  );
}

/** The expanded card's "which session" line. */
function SessionLine({ title, detail }: { title: string; detail?: string }) {
  return (
    <p className="flex items-center gap-1.5 text-sm text-muted-foreground">
      <SquarePenIcon aria-hidden className="size-3 shrink-0" />
      <span className="truncate">{title}</span>
      {detail && <span className="shrink-0">· {detail}</span>}
    </p>
  );
}

/** The session whose agent posted a suggestion, named when the sidebar has it loaded. */
function SuggestionOrigin({ sessionId, row }: { sessionId: string; row?: Conversation }) {
  const title = row ? conversationDisplayLabel(row) : undefined;
  const agentLabel = row ? getConversationAgentType(row) : undefined;
  return (
    <p
      className="flex items-center gap-1.5 text-sm text-muted-foreground"
      data-testid="inbox-suggestion-origin"
    >
      <SquarePenIcon aria-hidden className="size-3 shrink-0" />
      <span className="shrink-0">Posted from</span>
      <Link
        to={`/c/${encodeURIComponent(sessionId)}`}
        componentId="inbox.suggestion.open_origin"
        className="truncate underline underline-offset-2"
      >
        {title ?? "its session"}
      </Link>
      {agentLabel && agentLabel !== title && <span className="shrink-0">· {agentLabel}</span>}
    </p>
  );
}

/** What a suggestion is based on: sessions open here, other links in a new tab. */
function SuggestionLinks({ item }: { item: Suggestion }) {
  const headingId = useId();
  const seen = new Set<string>();
  const links = item.links.flatMap((link) => {
    const target = suggestionLinkTarget(link);
    const key = target && (target.kind === "session" ? target.path : target.href);
    if (!target || !key || seen.has(key)) return [];
    seen.add(key);
    return [{ key, link, target }];
  });
  if (links.length === 0) return null;
  return (
    <section aria-labelledby={headingId} className="flex flex-col gap-1 text-sm">
      <h3 id={headingId} className="text-xs font-medium text-muted-foreground">
        Source
      </h3>
      <ul className="flex flex-col gap-1">
        {links.map(({ key, link, target }) => (
          <li key={key} className="truncate">
            {target.kind === "session" ? (
              <Link
                to={target.path}
                componentId="inbox.suggestion.open_session"
                className="underline underline-offset-2"
              >
                {link.label ?? "Open session"}
              </Link>
            ) : (
              <a
                href={target.href}
                target="_blank"
                rel="noopener noreferrer"
                className="underline underline-offset-2"
              >
                {link.label ?? link.ref}
              </a>
            )}
          </li>
        ))}
      </ul>
    </section>
  );
}

function InboxActions({ children }: { children: ReactNode }) {
  return (
    <div className="flex items-center justify-end gap-1 pt-0.5 mobile-app:flex-col mobile-app:items-stretch">
      {children}
    </div>
  );
}

/**
 * The expanded unread card's latest-output preview. When the preview cut the
 * reply, hovering or focusing it shows the whole reply, rendered like the chat.
 */
function LatestOutputPreview({ preview, fullText }: { preview: string; fullText?: string }) {
  const className = "mt-2 text-ui font-medium break-words whitespace-pre-wrap";
  if (fullText === undefined) return <p className={className}>{preview}</p>;
  return (
    // The close delay lets the pointer cross into the card to scroll it.
    <HoverCard openDelay={300} closeDelay={150}>
      <HoverCardTrigger asChild>
        <p
          tabIndex={0}
          className={cn(
            className,
            "cursor-default rounded-sm outline-none focus-visible:ring-3 focus-visible:ring-ring/50",
          )}
        >
          {preview}
        </p>
      </HoverCardTrigger>
      <HoverCardContent
        side="bottom"
        align="start"
        collisionPadding={8}
        className="max-h-[min(60vh,32rem,var(--radix-hover-card-content-available-height))] w-[min(40rem,calc(100vw-2rem))] overflow-y-auto p-3"
      >
        {/* No session is open here, so file paths stay plain text instead of
            resolving against whichever session the file viewer last showed. */}
        <FileViewerContext.Provider value={null}>
          <FilePathAwareMessageResponse>{fullText}</FilePathAwareMessageResponse>
        </FileViewerContext.Provider>
      </HoverCardContent>
    </HoverCard>
  );
}

/** The expanded unread card's reply box; its Send button lives in the action row. */
function InboxReplyField({
  label,
  value,
  onChange,
  onSubmit,
  sending,
  error,
  submitWithModEnter,
  preventsKeyboardSubmit,
  focusRequest,
  onFocusHandled,
}: {
  label: string;
  value: string;
  onChange: (value: string) => void;
  onSubmit: () => void;
  sending: boolean;
  error?: string;
  submitWithModEnter: boolean;
  preventsKeyboardSubmit: boolean;
  /** A new value focuses the field, with the caret after the draft. */
  focusRequest?: number;
  onFocusHandled?: () => void;
}) {
  const errorId = useId();
  const fieldRef = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (focusRequest === undefined) return;
    const textarea = fieldRef.current?.querySelector("textarea");
    if (!textarea) return;
    textarea.focus();
    textarea.setSelectionRange(textarea.value.length, textarea.value.length);
    onFocusHandled?.();
    // Only a new request moves focus; the callback's identity changes every render.
    // oxlint-disable-next-line react-hooks/exhaustive-deps
  }, [focusRequest]);
  // Safari confirms an IME candidate with an Enter that isn't flagged as
  // composing, so track composition like the chat composer does.
  const isComposingRef = useRef(false);
  return (
    <div ref={fieldRef} className="flex flex-col gap-1.5">
      <Textarea
        aria-label={label}
        aria-invalid={error !== undefined}
        aria-describedby={error === undefined ? undefined : errorId}
        placeholder="Reply…"
        value={value}
        // Read-only rather than disabled, so focus stays put for a retry.
        readOnly={sending}
        aria-busy={sending}
        // `setRangeText` (Alt+Enter's fallback) ignores `readonly`, and an edit
        // would drop the sending state, so the box takes no input while it sends.
        onChange={(event) => {
          if (!sending) onChange(event.target.value);
        }}
        onKeyDown={(event) => {
          if (sending) {
            if (event.key === "Enter") event.preventDefault();
            return;
          }
          if (isImeCompositionKeyEvent(event, isComposingRef.current)) return;
          const keyEvent = { ...event, isComposing: event.nativeEvent.isComposing };
          // Alt+Enter is a newline in the composer too; browsers insert nothing for it.
          if (isComposerAltNewlineKey(keyEvent)) {
            event.preventDefault();
            insertComposerText(event.currentTarget, "\n");
            return;
          }
          // Same send chord as the chat composer, including the Mod+Enter preference.
          if (!isComposerSendKey(keyEvent, submitWithModEnter, preventsKeyboardSubmit)) {
            return;
          }
          event.preventDefault();
          onSubmit();
        }}
        onCompositionStart={() => {
          isComposingRef.current = true;
        }}
        onCompositionEnd={() => {
          isComposingRef.current = false;
        }}
        className="max-h-48 min-h-14 resize-none"
      />
      {error && (
        <p id={errorId} role="alert" className="text-sm text-destructive">
          {error}
        </p>
      )}
    </div>
  );
}

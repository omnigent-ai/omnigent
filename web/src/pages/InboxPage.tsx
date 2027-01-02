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
 * Sessions with unseen agent output are deliberately left out: the sidebar's
 * unread dots and the Kanban board already show them, and the Inbox (and its
 * sidebar badge) keeps to items that need something from the viewer.
 *
 * Every kind renders as the same card: a one-line row (kind tile, label,
 * session title — preview, time, unread dot) that expands in place. All
 * items sort newest first under recency headers ("Just now", "Earlier
 * today", …). Only the newest approval starts expanded; manual toggles are
 * keyed by item, so they stick as new items arrive. Tabs narrow the list
 * to "Awaiting response" (approvals) or the Omni Advisor's suggestions; the
 * pick persists per device. A menu beside the tabs holds bulk actions: decline
 * the loaded awaiting prompts after a confirmation.
 *
 * Deliberately NOT here: dismissing approvals and mentions — neither
 * exists as a server concept. Resolving (or the prompt timing out) is
 * what clears an approval.
 */

import { useDocumentTitle } from "@/lib/documentTitle";
import type { AutomationFailure } from "@/lib/scheduledTasksApi";
import { describeRunFailure } from "@/lib/scheduleText";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useEffect, useId, useState, type ComponentProps, type ReactNode } from "react";
import { useQueries, useQueryClient } from "@tanstack/react-query";
import {
  AlertTriangleIcon,
  ArrowRightIcon,
  CheckIcon,
  ChevronDownIcon,
  EllipsisVerticalIcon,
  HandIcon,
  InboxIcon,
  LightbulbIcon,
  Loader2Icon,
  PlayIcon,
  SendIcon,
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
import { ButtonGroup } from "@/components/ui/button-group";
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
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import { Tabs, TabsList, TabsTrigger } from "@/components/ui/tabs";
import { showToast } from "@/components/ui/toast";
import { markCommentsSeen } from "@/hooks/useSeenComments";
import { useSidebarData } from "@/hooks/useSidebarData";
import { clearUnreadOverride, markConversationRead } from "@/hooks/useUnseenConversations";
import {
  groupInboxEntries,
  RESUME_INTERRUPTED_RUN_PROMPT,
  type CommentInboxItem,
  type InboxItem,
  interruptedRunKey,
  type InterruptedRunItem,
} from "@/lib/inbox";
import {
  isInboxFilter,
  readInboxFilter,
  writeInboxFilter,
  type InboxFilter,
} from "@/lib/inboxFilterPreferences";
import { useAskUserQuestionDraftIds } from "@/lib/askUserQuestionDrafts";
import { newSessionLocation } from "@/lib/newSessionHandoff";
import {
  DISMISS_REASONS,
  DISMISS_WITHOUT_REASON,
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
import { isEditorLevel } from "@/lib/permissionsApi";
import { markReplyDelivered } from "@/lib/inboxReplyDelivery";
import { randomUUID } from "@/lib/randomUUID";
import { relativeTime } from "@/lib/relativeTime";
import { describeSendFailure } from "@/lib/sendFailure";
import { ApiError, HOST_OFFLINE_CODE, SANDBOX_STARTING_CODE, postEvent } from "@/lib/sessionsApi";
import { Link, useNavigate } from "@/lib/routing";
import { readOnlyReasonForSessionLabels } from "@/lib/sessionCapabilities";
import { useOmnigentAnalytics } from "@/lib/analytics";
import { userColor, userInitials } from "@/lib/userBadge";
import { cn } from "@/lib/utils";
import { FileViewerContext } from "@/shell/FileViewerContext";
import type { Conversation } from "@/hooks/useConversations";
import { sessionQueryOptions } from "@/hooks/useSession";
import { conversationDisplayLabel, getConversationAgentType } from "@/shell/sidebarNav";
import { InboxPaletteCommands } from "./inboxPaletteCommands";

// The server's hold message promises a resend the Inbox doesn't do.
const HOST_OFFLINE_RESUME_MESSAGE =
  "The host for this session is still offline, so the run can’t resume yet. Try again once it reconnects.";
// The Inbox doesn't resend a send refused while the sandbox starts, either.
const SANDBOX_STARTING_RESUME_MESSAGE =
  "The session's sandbox is still starting, so the run can’t resume yet. Try again shortly.";
const INTERRUPTED_RUN_PREVIEW = "The host disconnected before the agent finished.";
const INTERRUPTED_RUN_DETAIL =
  "The host disconnected while the agent was working, so the run stopped before it finished. Resume asks the agent to continue from where it left off.";
const INTERRUPTED_RUN_HOST_OFFLINE_DETAIL =
  "The host disconnected while the agent was working, so the run stopped before it finished. The host is still offline; resume once it reconnects.";

const REPLY_HOST_OFFLINE_MESSAGE =
  "The host for that session is still offline, so the reply can’t be sent yet. Try again once it reconnects.";
const REPLY_SANDBOX_STARTING_MESSAGE =
  "That session's sandbox is still starting, so the reply can’t be sent yet. Try again shortly.";
const REPLY_SENT_NOT_CLOSED_MESSAGE =
  "Your reply was sent, but this item couldn’t be closed. Click the button again to retry closing it, or dismiss it.";
const REPLY_SESSION_UNAVAILABLE_MESSAGE =
  "That session was deleted or you can no longer reply to it. Dismiss this item or open a new session instead.";

/** Per-interruption Resume state; absent means idle. `retryStableId` lets a retry dedupe. */
type ResumeStatus =
  { state: "sending" } | { state: "failed"; message: string; retryStableId: string };

type SendOutcome = { ok: true } | { ok: false; message: string };

/**
 * Send *text* to *sessionId* as the viewer's message and say whether it was
 * accepted. Failures come back as user-facing text, so callers keep their card
 * open with the reason. *stableId* makes a repeat of the same send idempotent.
 */
async function sendUserMessage(
  sessionId: string,
  text: string,
  stableId: string,
  offlineMessages: { hostOffline: string; sandboxStarting: string; unavailable?: string },
): Promise<SendOutcome> {
  try {
    const result = await postEvent(
      sessionId,
      {
        type: "message",
        data: {
          role: "user",
          content: [{ type: "input_text", text }],
          stable_id: stableId,
        },
      },
      // An offline host would otherwise record a failed turn while the POST answers `queued`.
      { holdWhenHostOffline: true },
    );
    if (result.denied) return { ok: false, message: "A policy blocked this message." };
    // Accepted but never to be delivered, e.g. the session failed to start.
    if (result.rejected) {
      return { ok: false, message: result.reason || "The session could not take this message." };
    }
    return { ok: true };
  } catch (error: unknown) {
    const code = error instanceof ApiError ? error.code : null;
    return {
      ok: false,
      message:
        code === HOST_OFFLINE_CODE
          ? offlineMessages.hostOffline
          : code === SANDBOX_STARTING_CODE
            ? offlineMessages.sandboxStarting
            : offlineMessages.unavailable !== undefined &&
                error instanceof ApiError &&
                (error.status === 404 || error.status === 403)
              ? offlineMessages.unavailable
              : describeSendFailure(error).message,
    };
  }
}

// The per-item fallback lists only unread items to mark read.
const UNREAD_ONLY = ["unread"] as const;

const INBOX_TABS: { value: InboxFilter; label: string }[] = [
  { value: "all", label: "All" },
  { value: "awaiting", label: "Awaiting response" },
  { value: "advisor", label: PROACTIVE_AGENT_DISPLAY_NAME },
];

const EMPTY_STATES: Record<InboxFilter, { title: string; body: string }> = {
  all: {
    title: "Nothing waiting on you",
    body: "When an agent needs your input, or someone comments on a file, it will show up here.",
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

// The decline confirmation names this many prompts, then counts the rest.
const DECLINE_PREVIEW_ITEMS = 5;

// "Mark all as read" lists at most this many pages of open suggestions per click.
const MARK_ALL_SUGGESTION_PAGES = 20;
// A capped run; on the advisor tab it may have passed only other
// agents' items, so it says where it stopped rather than what is still unread.
const MARK_ALL_STOPPED_PARTWAY =
  "Stopped partway through your suggestions. Click Mark all as read again to continue.";

/** One inbox card, tagged by kind, with the epoch-seconds time it sorts and groups by. */
export type InboxEntry =
  | { kind: "approval"; key: string; at: number; item: InboxItem }
  | { kind: "comment"; key: string; at: number; item: CommentInboxItem }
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
  useDocumentTitle("Inbox");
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
  const proactiveInbox = useProactiveInbox(identityReady, OPEN_SUGGESTION_STATUSES);
  // True while "Mark all as read" is still listing or marking suggestions.
  const [markingAll, setMarkingAll] = useState(false);
  // Prompts frozen when the decline confirmation opened; null while it's closed.
  const [declineTargets, setDeclineTargets] = useState<InboxItem[] | null>(null);
  // Manual expand/collapse toggles keyed by entry key. Anything not in
  // the map falls back to the default: expanded only for the newest
  // approval. Keying by id (not index) keeps a user's explicit toggles
  // stable when new items shift positions.
  const [expandedOverrides, setExpandedOverrides] = useState<Record<string, boolean>>({});
  const questionDraftIds = useAskUserQuestionDraftIds();
  const [resumeStatuses, setResumeStatuses] = useState<Record<string, ResumeStatus>>({});

  const { hasNextPage, isFetchingNextPage, fetchNextPage } = conversationsQuery;
  // One snapshot fetch per session that reports pending prompts (see `usePendingApprovalItems`);
  // persistent failures surface in the error banner below.
  const { items, snapshotQueries } = usePendingApprovalItems(allRows);
  // Off, the Inbox reads no sub-agent sessions: a mirrored prompt follows its listed session.
  const subagentReadOnlyChecks = isFeatureEnabled(serverInfo, "inbox_subagent_read_only");
  const targetSessionQueries = useQueries({
    queries: subagentReadOnlyChecks
      ? items.map((item) => ({
          ...sessionQueryOptions(item.resolveSessionId),
          enabled: item.resolveSessionId !== item.row.id,
        }))
      : [],
  });
  // Kept apart so the card can say whether the session or the viewer's access stops an answer.
  // The server authorizes a sub-agent's approval through its parent, so the listed row's
  // access decides it, not the sub-agent's own grant.
  const approvalAccess = items.map((item, index) => {
    const answerable = isEditorLevel(item.row.permission_level);
    if (item.resolveSessionId === item.row.id) {
      return {
        structurallyReadOnly: readOnlyReasonForSessionLabels(null, item.row) !== null,
        answerable,
      };
    }
    if (!subagentReadOnlyChecks) {
      return { structurallyReadOnly: false, answerable };
    }
    const target = targetSessionQueries[index]?.data;
    return {
      structurallyReadOnly: target == null || readOnlyReasonForSessionLabels(target, null) !== null,
      answerable,
    };
  });
  const approvalAccessById = new Map(
    items.map((item, index) => [item.elicitation.elicitationId, approvalAccess[index]]),
  );

  const showApprovals = filter === "all" || filter === "awaiting";
  // File comments, automation results, and interrupted runs.
  const showUnread = filter === "all";
  const showSuggestions = filter !== "awaiting";

  const visibleApprovals = showApprovals ? items : [];
  const visibleComments = showUnread ? commentInbox.items : [];
  const visibleAutomations = showUnread ? automationInbox.items : [];
  const visibleInterrupted = showUnread ? interruptedRuns.items : [];
  const listedSuggestions = proactiveInbox.items;
  const visibleSuggestions =
    showSuggestions && proactiveInbox.enabled
      ? advisorOnly
        ? listedSuggestions.filter(isAdvisorItem)
        : listedSuggestions
      : [];
  const visibleCount =
    visibleApprovals.length +
    visibleComments.length +
    visibleAutomations.length +
    visibleInterrupted.length +
    visibleSuggestions.length;
  const totalCount =
    items.length +
    commentInbox.items.length +
    automationInbox.items.length +
    interruptedRuns.items.length +
    proactiveInbox.items.length;
  const summary = [
    items.length > 0 && (items.length === 1 ? "1 approval" : `${items.length} approvals`),
    commentInbox.items.length > 0 &&
      (commentInbox.items.length === 1 ? "1 comment" : `${commentInbox.items.length} comments`),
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

  // With batch dismiss, close every open suggestion in scope; otherwise mark
  // unread ones read. Approvals stay until answered.
  // A run whose Resume is sending stays: a failed send hands it back.
  const interruptedToDismiss = visibleInterrupted.filter(
    (item) => resumeStatuses[interruptedRunKey(item)]?.state !== "sending",
  );
  const unreadSuggestions = visibleSuggestions.filter((item) => item.status === "unread");
  // The server's unread total covers the pages past the loaded ones for every
  // capability level, so the button stays up when the loaded suggestions are
  // all read but older ones are still unread.
  const unloadedUnreadSuggestions =
    showSuggestions && proactiveInbox.hasNextPage && !advisorOnly
      ? Math.max(0, proactiveInbox.unreadCount - unreadSuggestions.length)
      : 0;
  const markAllReadCount =
    visibleComments.length +
    visibleAutomations.length +
    interruptedToDismiss.length +
    (proactiveInbox.canDismissAll
      ? visibleSuggestions.length + unloadedUnreadSuggestions
      : unreadSuggestions.length + unloadedUnreadSuggestions);
  // The agent whose suggestions this tab lists (null on All); the bulk run's
  // scope and its saved continuation are both keyed by it.
  const scopeAgentId = advisorOnly && advisorSettings ? advisorSettings.agent_id : null;
  // Tabs stay switchable while a click is still marking, but Awaiting response
  // lists only approvals, so it never offers the action. A saved continuation
  // keeps the button up even when nothing in scope is counted: clicking
  // resumes the walk. The Advisor tab names no scope until its settings load.
  const resumingMarkAll =
    showSuggestions &&
    !(advisorOnly && advisorSettings === undefined) &&
    proactiveInbox.hasMarkAllContinuation(scopeAgentId);
  const showMarkAllRead =
    filter !== "awaiting" && (markAllReadCount > 0 || markingAll || resumingMarkAll);
  /** Refetch, then report that the walk stopped partway: its remaining rows
      may hold open items or only closed history — the walk stopped either
      way. */
  const reportStoppedPartway = async () => {
    await queryClient.refetchQueries({
      queryKey: [PROACTIVE_INBOX_QUERY_ROOT],
      type: "active",
    });
    showToast(MARK_ALL_STOPPED_PARTWAY);
  };

  const markSuggestionsRead = async () => {
    const advisorAgentId = scopeAgentId;
    // The server closes or reads the items in bounded batches, and each write
    // only touches items still open, so a response recorded meanwhile — in
    // this tab or another — keeps its resolution.
    if (proactiveInbox.canDismissAll) {
      if (advisorOnly && advisorSettings === undefined) return;
      const outcome = await proactiveInbox.markAllRead(advisorAgentId, true);
      if (outcome === "failed") showToast("Couldn’t dismiss every suggestion. Try again.");
      else if (outcome === "partial") await reportStoppedPartway();
      return;
    }
    if (proactiveInbox.canMarkAllRead) {
      if (advisorOnly && advisorSettings === undefined) return;
      const outcome = await proactiveInbox.markAllRead(advisorAgentId, false);
      if (outcome === "failed") showToast("Couldn’t mark every suggestion as read. Try again.");
      else if (outcome === "partial") await reportStoppedPartway();
      return;
    }
    // Servers without a batch call mark one suggestion at a time, so list
    // those past the loaded pages. Items are only ever marked read here — a
    // server that cannot dismiss in batches is never asked to.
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
    markCommentsSeen(visibleComments.map(({ comment }) => comment.id));
    for (const item of visibleAutomations) automationInbox.markRead(item.runId);
    for (const item of interruptedToDismiss) dismissInterruptedRun(item);
    // A saved continuation counts as work even when nothing is listed and no
    // page remains: the walk stopped partway and clicking resumes it.
    const suggestionWork =
      resumingMarkAll ||
      (proactiveInbox.canDismissAll
        ? visibleSuggestions.length > 0 || (showSuggestions && proactiveInbox.hasNextPage)
        : unreadSuggestions.length > 0 ||
          unloadedUnreadSuggestions > 0 ||
          (showSuggestions && proactiveInbox.hasNextPage));
    if (suggestionWork) {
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

  // A native prompt mid-delivery already carries a decision; its card only offers a retry.
  // A question with unsent answers stays for the user to finish.
  const declinable = visibleApprovals.filter(
    (item) =>
      // Read-only, as the card treats it: a structurally read-only session, no edit access,
      // or the server already refused (403).
      !(approvalAccessById.get(item.elicitation.elicitationId)?.structurallyReadOnly ?? true) &&
      isEditorLevel(item.row.permission_level) &&
      failureFor(item)?.reason !== "forbidden" &&
      verdictFor(item) === undefined &&
      (item.elicitation.nativeDelivery?.state ?? "ready") === "ready" &&
      !questionDraftIds.has(item.elicitation.elicitationId),
  );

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
    void sendUserMessage(sessionId, RESUME_INTERRUPTED_RUN_PROMPT, stableId, {
      hostOffline: HOST_OFFLINE_RESUME_MESSAGE,
      sandboxStarting: SANDBOX_STARTING_RESUME_MESSAGE,
    }).then((outcome) => {
      if (!outcome.ok) {
        setResumeStatuses((prev) => ({
          ...prev,
          [statusKey]: { state: "failed", message: outcome.message, retryStableId: stableId },
        }));
        return;
      }
      dismissInterruptedRun(item);
      // Resuming is reading: undo only an explicit "Mark as unread".
      clearUnreadOverride(sessionId);
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      showToast(`Resumed ${title}`);
    });
  };
  /**
   * Send a reply action's prompt to the session that posted the item, in place,
   * then resolve the item. Progress lives in the Inbox scope, and a delivery is
   * also kept in storage, so neither leaving the page nor a reload resends it. The
   * stable id derives from item and action so the server's storage dedupes a repeat;
   * that does not stop a runner that restarted from running it again.
   */
  const replyToSourceSession = (item: Suggestion, index: number, sessionTitle: string) => {
    const action = item.actions[index];
    const previous = proactiveInbox.replyStatus(item.id);
    if (!action || previous?.state === "sending") return;
    // Delivered but not closed: only the same action's close is retried; nothing is sent.
    if (previous?.state === "delivered") {
      if (previous.index === index) closeDeliveredReply(item, index);
      return;
    }
    proactiveInbox.setReplyStatus(item.id, { state: "sending", index });
    void sendUserMessage(item.sourceSessionId, action.prompt, replyStableId(item.id, index), {
      hostOffline: REPLY_HOST_OFFLINE_MESSAGE,
      sandboxStarting: REPLY_SANDBOX_STARTING_MESSAGE,
      unavailable: REPLY_SESSION_UNAVAILABLE_MESSAGE,
    }).then((outcome) => {
      if (!outcome.ok) {
        proactiveInbox.setReplyStatus(item.id, {
          state: "failed",
          index,
          message: outcome.message,
        });
        return;
      }
      // Recorded before the close, so a reload can't send it again.
      markReplyDelivered(item.id, index);
      void queryClient.invalidateQueries({ queryKey: ["conversations"] });
      showToast(`Sent to ${sessionTitle}`);
      closeDeliveredReply(item, index);
    });
  };
  /** Resolve an item whose reply was accepted; on failure, remember the delivery. */
  const closeDeliveredReply = (item: Suggestion, index: number) => {
    proactiveInbox.setReplyStatus(item.id, { state: "sending", index });
    void proactiveInbox
      .update(
        item.id,
        { resolution: "action_taken", resolutionAction: index },
        // The card says so below, so the generic toast would only repeat it.
        { onError: () => {} },
      )
      .then((closed) => {
        // A successful close already dropped the item's reply progress.
        if (!closed) {
          proactiveInbox.setReplyStatus(item.id, { state: "delivered", index });
        }
      });
  };
  const rowsById = new Map(allRows.map((row) => [row.id, row]));
  const renderEntry = (entry: InboxEntry) => {
    const expanded = expandedOverrides[entry.key] ?? entry.key === defaultExpandedKey;
    const onToggle = () => {
      trackClick(`inbox.${entry.kind}.toggle_expanded`, "button");
      setExpandedOverrides((prev) => ({ ...prev, [entry.key]: !expanded }));
    };
    if (entry.kind === "suggestion") {
      const { item } = entry;
      const resolve = (change: SuggestionUpdate) => void proactiveInbox.update(item.id, change);
      const onToggleSuggestion = () => {
        if (!expanded && item.status === "unread") {
          proactiveInbox.update(item.id, { status: "read" });
        }
        onToggle();
      };
      const fromAdvisor = isAdvisorItem(item);
      const sourceRow = rowsById.get(item.sourceSessionId);
      const sourceTitle = sourceRow ? conversationDisplayLabel(sourceRow) : "the source session";
      const replyStatus = proactiveInbox.replyStatus(item.id);
      const replying = replyStatus?.state === "sending";
      const takeAction = (index: number) => {
        const action = item.actions[index];
        if (!action) return;
        if (action.target === "source_session") {
          replyToSourceSession(item, index, sourceTitle);
          return;
        }
        resolve({ resolution: "action_taken", resolutionAction: index });
        // The user reviews and sends the prompt from the composer.
        navigate(newSessionLocation(action.prompt, []));
      };
      const replyActions = item.actions.flatMap((action, index) =>
        action.target === "source_session" ? [{ action, index }] : [],
      );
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
          {replyActions.length > 0 && (
            <SuggestionReplies itemId={item.id} sessionTitle={sourceTitle} replies={replyActions} />
          )}
          {(replyStatus?.state === "failed" || replyStatus?.state === "delivered") && (
            <p role="alert" className="text-sm text-status-red">
              {replyStatus.state === "failed" ? replyStatus.message : REPLY_SENT_NOT_CLOSED_MESSAGE}
            </p>
          )}
          <InboxActions>
            {/* Split button: Dismiss closes the item at once; the caret opens
                the reason menu for a dismissal that says why. */}
            <ButtonGroup>
              <Button
                variant="outline"
                size="xs"
                className={OUTLINE_ACTION}
                componentId="inbox.suggestion.dismiss"
                disabled={replying}
                onClick={() => resolve(DISMISS_WITHOUT_REASON)}
              >
                Dismiss
              </Button>
              <DropdownMenu>
                <DropdownMenuTrigger asChild>
                  <Button
                    variant="outline"
                    size="xs"
                    className={OUTLINE_ACTION}
                    aria-label="More dismiss options"
                    disabled={replying}
                    componentId="inbox.suggestion.dismiss_options"
                  >
                    <ChevronDownIcon className="size-3.5" />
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
            </ButtonGroup>
            {item.actions.map((action, index) => (
              <Button
                // Agent actions are a fixed list per item; the label can repeat.
                // oxlint-disable-next-line react/no-array-index-key
                key={index}
                size="xs"
                className={index === 0 ? PRIMARY_ACTION : OUTLINE_ACTION}
                variant={index === 0 ? undefined : "outline"}
                disabled={
                  replying || (replyStatus?.state === "delivered" && replyStatus.index !== index)
                }
                aria-describedby={
                  action.target === "source_session" ? replyPromptId(item.id, index) : undefined
                }
                onClick={() => takeAction(index)}
                componentId="inbox.suggestion.action"
              >
                {replying && replyStatus.index === index && (
                  <Loader2Icon className="size-3.5 animate-spin" />
                )}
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
      // A failure the agent reported shows the agent's own reason.
      const detail = item.reason ?? failure.reason;
      const reason = failure.stage ? `${failure.stage} · ${detail}` : detail;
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
      const access = approvalAccessById.get(item.elicitation.elicitationId);
      const structurallyReadOnly = access?.structurallyReadOnly ?? true;
      const answerable = access?.answerable ?? false;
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
            onSubmit={structurallyReadOnly || !answerable ? () => {} : makeSubmit(item)}
            readOnly={structurallyReadOnly}
            answerable={answerable}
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
          <p className="mt-2 text-ui font-medium break-words whitespace-pre-wrap">{comment.body}</p>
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
          showDecline={showApprovals}
          declineCount={declinable.length}
          loadedOnly={hasNextPage}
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
          resumeSending={(item) => resumeStatuses[interruptedRunKey(item)]?.state === "sending"}
          handlers={{
            chooseFilter,
            navigate,
            markAutomationRead: automationInbox.markRead,
            dismissInterruptedRun,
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
 * items it acts on.
 */
function InboxBulkActions({
  showDecline,
  declineCount,
  loadedOnly,
  onDecline,
}: {
  /** The tab lists awaiting responses. */
  showDecline: boolean;
  /** Prompts bulk decline would answer; one session can have several. */
  declineCount: number;
  /** More items exist than are loaded, so the counts cover only part of the tab. */
  loadedOnly: boolean;
  onDecline: () => void;
}) {
  const { trackClick } = useOmnigentAnalytics();
  const showDeclineItem = showDecline && declineCount > 0;
  if (!showDeclineItem) return null;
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

/**
 * The send's stable id, 32 lowercase hex as the server requires: an item's id
 * (also 32 hex) with the action index in the last two digits. The same action
 * always sends under the same id, which the server's storage dedupes.
 */
function replyStableId(itemId: string, index: number): string {
  return /^[0-9a-f]{32}$/.test(itemId)
    ? `${itemId.slice(0, 30)}${index.toString(16).padStart(2, "0")}`
    : randomUUID().replace(/-/g, "");
}

const replyPromptId = (itemId: string, index: number) => `inbox-reply-${itemId}-${index}`;

/** Show each agent-authored reply before it is sent as the viewer's message. */
function SuggestionReplies({
  itemId,
  sessionTitle,
  replies,
}: {
  itemId: string;
  sessionTitle: string;
  replies: { action: { label: string; prompt: string }; index: number }[];
}) {
  const headingId = useId();
  return (
    <section
      aria-labelledby={headingId}
      className="flex flex-col gap-1 text-sm"
      data-testid="inbox-suggestion-replies"
    >
      <h3
        id={headingId}
        className="flex items-center gap-1.5 text-xs font-medium text-muted-foreground"
      >
        <SendIcon aria-hidden className="size-3 shrink-0" />
        <span className="truncate">Sent as your message to {sessionTitle}</span>
      </h3>
      <ul className="flex flex-col gap-1">
        {replies.map(({ action, index }) => (
          <li key={index} className="flex flex-col rounded-md border border-border px-2 py-1">
            <span className="text-xs font-medium">{action.label}</span>
            <span
              id={replyPromptId(itemId, index)}
              className="max-h-32 overflow-auto whitespace-pre-wrap break-words text-muted-foreground"
              // Long prompts scroll; the keyboard must be able to reach them.
              tabIndex={0}
            >
              {action.prompt}
            </span>
          </li>
        ))}
      </ul>
    </section>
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

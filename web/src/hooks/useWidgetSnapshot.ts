// Keeps the iOS home-screen widgets' summary current. Mounted once in the app
// shell; does nothing outside a shell with widgets (`supportsWidgetSnapshot`).

import { useQueries, useQuery } from "@tanstack/react-query";
import { useEffect, useMemo, useRef } from "react";
import type { Conversation } from "@/hooks/useConversations";
import { useAutomationsEnabled } from "@/hooks/useConversations";
import { SCHEDULED_TASKS_KEY } from "@/hooks/useScheduledTasks";
import { useLoadedConversations } from "@/hooks/useSidebarData";
import { isConversationUnseen, useUnseenTick } from "@/hooks/useUnseenConversations";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { publishWidgetSnapshot, supportsWidgetSnapshot } from "@/lib/nativeBridge";
import { listScheduledTasks, type ScheduledTask } from "@/lib/scheduledTasksApi";
import { fetchJournalPage, type JournalEntry } from "@/lib/sessionJournal";
import { showsUnreadFor } from "@/lib/sessionMute";
import { buildWidgetSnapshot, widgetPlanSessionIds } from "@/lib/widgetSnapshot";

/** Coalesces bursts of list updates (every turn start and end) into one send. */
const PUBLISH_DEBOUNCE_MS = 5_000;
/** Resend an unchanged summary this often, so the widgets can tell it's current. */
const REFRESH_UNCHANGED_MS = 5 * 60_000;
/**
 * The widgets need the automations list on every page, unlike the Automations
 * page's 60 s poll, which is page-scoped by contract. This slower poll shares
 * its cache and runs only in a shell with widgets, while the app is in front.
 */
const AUTOMATIONS_POLL_MS = 5 * 60_000;
const JOURNAL_POLL_MS = 60_000;
const JOURNAL_PAGE_LIMIT = "100";
/** Pages read back to find a long session's current plan; older ones are left out. */
export const WIDGET_JOURNAL_MAX_PAGES = 5;
const NO_AUTOMATIONS: ScheduledTask[] = [];

/**
 * A session's newest journal entries, in position order, reaching back to its
 * current plan when that is within {@link WIDGET_JOURNAL_MAX_PAGES} pages.
 */
export async function loadWidgetJournal(conversationId: string): Promise<JournalEntry[]> {
  const entries: JournalEntry[] = [];
  let after: string | null = null;
  /* oxlint-disable no-await-in-loop -- each page needs the previous page's last entry */
  for (let page = 0; page < WIDGET_JOURNAL_MAX_PAGES; page += 1) {
    const query: Record<string, string> = { order: "desc", limit: JOURNAL_PAGE_LIMIT };
    if (after) query.after = after;
    const next = await fetchJournalPage(conversationId, query);
    entries.push(...next.data);
    if (next.data.some((entry) => entry.kind === "plan") || !next.has_more || !next.last_id) break;
    after = next.last_id;
  }
  /* oxlint-enable no-await-in-loop */
  return entries.sort((left, right) => left.position - right.position);
}

function isUnread(conversation: Conversation): boolean {
  return showsUnreadFor(
    conversation,
    isConversationUnseen(conversation.id, conversation.updated_at, conversation.status),
  );
}

/** The snapshot without its build time, to tell whether anything changed. */
function contentKey(json: string): string {
  return json.replace(/"generatedAt":\d+,/, "");
}

export function useWidgetSnapshot(): void {
  const supported = useMemo(supportsWidgetSnapshot, []);
  const serverInfo = useServerInfo();
  const ready = serverInfo !== "loading";
  const automationsEnabled = useAutomationsEnabled() && supported;
  const journalsEnabled =
    supported &&
    ready &&
    isFeatureEnabled(serverInfo, "workflows") &&
    serverInfo.session_journal === true;
  const automationPages = ready && isFeatureEnabled(serverInfo, "automations_v2");
  const { data: loaded } = useLoadedConversations();
  const conversations = useMemo(() => loaded?.pages.flatMap((page) => page.data), [loaded]);
  const unseenTick = useUnseenTick(supported);

  const automations = useQuery<ScheduledTask[]>({
    queryKey: SCHEDULED_TASKS_KEY,
    queryFn: listScheduledTasks,
    enabled: automationsEnabled,
    staleTime: AUTOMATIONS_POLL_MS,
    refetchInterval: AUTOMATIONS_POLL_MS,
  });

  const planSessionIds = useMemo(
    () => (supported && conversations ? widgetPlanSessionIds(conversations, isUnread) : []),
    // unseenTick changes which sessions read as unread.
    // eslint-disable-next-line react-hooks/exhaustive-deps
    [supported, conversations, unseenTick],
  );
  const journalResults = useQueries({
    queries: planSessionIds.map((id) => ({
      queryKey: ["widget-session-journal", id] as const,
      queryFn: () => loadWidgetJournal(id),
      enabled: journalsEnabled,
      staleTime: JOURNAL_POLL_MS / 2,
      refetchInterval: JOURNAL_POLL_MS,
    })),
  });
  const journalsKey = journalResults.map((result) => result.dataUpdatedAt).join(",");
  const journals = useMemo(() => {
    const map = new Map<string, JournalEntry[]>();
    journalResults.forEach((result, index) => {
      if (result.data) map.set(planSessionIds[index], result.data);
    });
    return map;
    // journalsKey tracks every result's data; the array itself is new each render.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [journalsKey, planSessionIds]);

  const automationList = automations.data ?? NO_AUTOMATIONS;
  const lastSent = useRef<{ key: string; at: number } | null>(null);
  const buildRef = useRef<() => string | null>(() => null);
  buildRef.current = () => {
    // Never publish from a list still loading: an empty summary would clear the widgets.
    if (!supported || conversations === undefined) return null;
    return JSON.stringify(
      buildWidgetSnapshot({
        conversations,
        automations: automationList,
        journals,
        isUnread,
        automationPages,
        nowMs: Date.now(),
      }),
    );
  };

  const send = (force: boolean) => {
    const json = buildRef.current();
    if (json === null) return;
    const key = contentKey(json);
    const now = Date.now();
    const previous = lastSent.current;
    if (!force && previous?.key === key && now - previous.at < REFRESH_UNCHANGED_MS) return;
    lastSent.current = { key, at: now };
    publishWidgetSnapshot(json);
  };
  const sendRef = useRef(send);
  sendRef.current = send;

  useEffect(() => {
    if (!supported) return;
    const timer = setTimeout(() => sendRef.current(false), PUBLISH_DEBOUNCE_MS);
    return () => clearTimeout(timer);
  }, [supported, conversations, automationList, journals, automationPages, unseenTick]);

  useEffect(() => {
    if (!supported) return;
    // Leaving the app is when the widgets matter, so send what's pending now.
    const onVisibility = () => {
      if (document.visibilityState === "hidden") sendRef.current(true);
    };
    const refresh = setInterval(() => sendRef.current(false), REFRESH_UNCHANGED_MS);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      clearInterval(refresh);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [supported]);
}

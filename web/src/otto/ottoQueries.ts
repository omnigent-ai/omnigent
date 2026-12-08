// React Query hooks over Otto's client (`ottoApi`), kept in their own module so tests
// can stub the client's functions.
import {
  type QueryClient,
  useInfiniteQuery,
  useMutation,
  useQuery,
  useQueryClient,
} from "@tanstack/react-query";
import { useEffect } from "react";

import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { type ActivityFilter, listOttoActivity } from "./activityApi";
import {
  type NeedsYouItem,
  type NeedsYouList,
  type NewOttoRule,
  type OttoRules,
  type OttoStatus,
  type SnoozeChoice,
  answerOttoPrompt,
  createOttoRule,
  deleteOttoRule,
  dismissSuggestion,
  getOttoStatus,
  getOttoRules,
  listNeedsYou,
  getOttoNotificationPrefs,
  getOttoPermissionMode,
  listOttoItems,
  listOttoPrompts,
  markOttoSeen,
  openOtto,
  saveOttoNotificationPrefs,
  saveOttoPermissionMode,
  runOttoPersonAction,
  sendToOtto,
  setNeedsYouDismissed,
  snoozeNeedsYou,
  snoozeSuggestion,
  snoozeUntil,
  updateOttoRule,
  type OttoPermissionMode,
} from "./ottoApi";
import type { OttoPersonAction } from "./ottoChat";
import { type OttoNotificationPrefs, applyNotificationPrefsPatch } from "./ottoNotifications";
import { recordSnooze } from "./ottoSeenStore";

export const OTTO_QUERY_KEYS = {
  status: ["otto", "status"] as const,
  open: ["otto", "open"] as const,
  needsYou: ["otto", "needs-you"] as const,
  items: (sessionId: string) => ["otto", "items", sessionId] as const,
  prompts: (sessionId: string) => ["otto", "prompts", sessionId] as const,
  activity: (filter: ActivityFilter) => ["otto", "activity", filter] as const,
  notificationPrefs: ["otto", "notification-prefs"] as const,
  permissionMode: ["otto", "permission-mode"] as const,
  rules: ["otto", "rules"] as const,
};

/** Otto is off unless the server advertises the `assistant` feature. */
export function useOttoEnabled(): boolean {
  return isFeatureEnabled(useServerInfo(), "assistant");
}

/** How often Otto is checked while it's busy, so its reply shows up soon after it's posted. */
export const OTTO_BUSY_POLL_MS = 3_000;
const OTTO_IDLE_POLL_MS = 30_000;

function isBusy(status: OttoStatus | undefined): boolean {
  return status?.state === "working" || status?.state === "starting";
}

export function useOttoStatus() {
  const enabled = useOttoEnabled();
  return useQuery({
    queryKey: OTTO_QUERY_KEYS.status,
    queryFn: getOttoStatus,
    enabled,
    refetchInterval: (query) => (isBusy(query.state.data) ? OTTO_BUSY_POLL_MS : OTTO_IDLE_POLL_MS),
  });
}

/** Opening Otto's page creates the person's Otto on their first visit; nothing else does. */
export function useOpenOtto() {
  const enabled = useOttoEnabled();
  const queryClient = useQueryClient();
  return useQuery({
    queryKey: OTTO_QUERY_KEYS.open,
    queryFn: async () => {
      const opened = await openOtto();
      // A status read already in flight may still say `not_started`; this answer is newer.
      await queryClient.cancelQueries({ queryKey: OTTO_QUERY_KEYS.status });
      queryClient.setQueryData(OTTO_QUERY_KEYS.status, opened);
      return opened;
    },
    enabled,
    staleTime: Infinity,
    refetchOnWindowFocus: false,
  });
}

export function useNeedsYou() {
  const enabled = useOttoEnabled();
  return useQuery({
    queryKey: OTTO_QUERY_KEYS.needsYou,
    queryFn: listNeedsYou,
    enabled,
    refetchInterval: 30_000,
  });
}

/** Otto's chat. It's read again while Otto is busy and as soon as Otto has something new. */
export function useOttoItems(status: OttoStatus | undefined) {
  const sessionId = status?.sessionId ?? null;
  const query = useQuery({
    queryKey: OTTO_QUERY_KEYS.items(sessionId ?? ""),
    queryFn: () => listOttoItems(sessionId ?? ""),
    enabled: sessionId !== null,
    refetchInterval: isBusy(status) ? OTTO_BUSY_POLL_MS : OTTO_IDLE_POLL_MS,
  });
  const unreadItemId = status?.unreadItemId ?? null;
  const { data, refetch } = query;
  const unreadMissing =
    unreadItemId !== null && data !== undefined && !data.some((item) => item.id === unreadItemId);
  useEffect(() => {
    if (unreadMissing) void refetch();
  }, [unreadMissing, unreadItemId, refetch]);
  return query;
}

/** The "Ask first" cards Otto is waiting on, read as often as its chat. */
export function useOttoPrompts(status: OttoStatus | undefined) {
  const sessionId = status?.sessionId ?? null;
  return useQuery({
    queryKey: OTTO_QUERY_KEYS.prompts(sessionId ?? ""),
    queryFn: () => listOttoPrompts(sessionId ?? ""),
    enabled: sessionId !== null,
    refetchInterval: isBusy(status) ? OTTO_BUSY_POLL_MS : OTTO_IDLE_POLL_MS,
  });
}

export function useAnswerOttoPrompt(sessionId: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({
      elicitationId,
      action,
    }: {
      elicitationId: string;
      action: "accept" | "decline";
    }) => {
      if (sessionId === null) throw new Error("Otto isn't ready yet.");
      return answerOttoPrompt(sessionId, elicitationId, action);
    },
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: OTTO_QUERY_KEYS.prompts(sessionId ?? "") }),
        queryClient.invalidateQueries({ queryKey: OTTO_QUERY_KEYS.items(sessionId ?? "") }),
        queryClient.invalidateQueries({ queryKey: OTTO_QUERY_KEYS.status }),
      ]);
    },
  });
}

export function useSendToOtto(sessionId: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ text, images = [] }: { text: string; images?: File[] }) => {
      if (sessionId === null) throw new Error("Otto isn't ready yet.");
      return sendToOtto(sessionId, text, images);
    },
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: OTTO_QUERY_KEYS.items(sessionId ?? "") }),
        queryClient.invalidateQueries({ queryKey: OTTO_QUERY_KEYS.status }),
      ]);
    },
  });
}

/** Tell the server the person has seen the chat, which clears Otto's unread dot. */
export function useMarkOttoSeen() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: markOttoSeen,
    onSuccess: async () => {
      await queryClient.invalidateQueries({ queryKey: OTTO_QUERY_KEYS.status });
    },
  });
}

export function useSnoozeNeedsYou() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: async ({ itemId, choice }: { itemId: string; choice: SnoozeChoice }) => {
      const until = snoozeUntil(choice);
      await snoozeNeedsYou(itemId, until, choice);
      await recordSnooze(itemId, until.getTime());
    },
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: OTTO_QUERY_KEYS.needsYou }),
        queryClient.invalidateQueries({ queryKey: OTTO_QUERY_KEYS.status }),
      ]);
    },
  });
}

/**
 * Dismiss a Needs-you item, or bring one back. The list moves the item at once and rolls back if
 * the server refuses; the sidebar count follows from the server.
 */
export function useSetNeedsYouDismissed() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ item, dismissed }: { item: NeedsYouItem; dismissed: boolean }) =>
      setNeedsYouDismissed(item.id, dismissed),
    onMutate: async ({ item, dismissed }) => {
      await queryClient.cancelQueries({ queryKey: OTTO_QUERY_KEYS.needsYou });
      const before = queryClient.getQueryData<NeedsYouList>(OTTO_QUERY_KEYS.needsYou);
      if (before) {
        const items = before.items.filter((entry) => entry.id !== item.id);
        const others = before.dismissed.filter((entry) => entry.id !== item.id);
        queryClient.setQueryData<NeedsYouList>(OTTO_QUERY_KEYS.needsYou, {
          ...before,
          items: dismissed ? items : [...items, item],
          dismissed: dismissed ? [...others, item] : others,
        });
      }
      return { before };
    },
    onError: (_error, _variables, context) => {
      if (context?.before) queryClient.setQueryData(OTTO_QUERY_KEYS.needsYou, context.before);
    },
    onSettled: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: OTTO_QUERY_KEYS.needsYou }),
        queryClient.invalidateQueries({ queryKey: OTTO_QUERY_KEYS.status }),
      ]);
    },
  });
}

/** Otto's Activity for one filter, newest first, paged back with `fetchNextPage`. */
export function useOttoActivity(filter: ActivityFilter, enabled: boolean) {
  return useInfiniteQuery({
    queryKey: OTTO_QUERY_KEYS.activity(filter),
    queryFn: ({ pageParam }) => listOttoActivity({ before: pageParam, filter }),
    initialPageParam: null as number | null,
    getNextPageParam: (page) => page.nextBefore ?? undefined,
    enabled,
  });
}

/** The person's preferences for Otto's notifications. */
export function useOttoNotificationPrefs() {
  const enabled = useOttoEnabled();
  return useQuery({
    queryKey: OTTO_QUERY_KEYS.notificationPrefs,
    queryFn: getOttoNotificationPrefs,
    enabled,
  });
}

/** Saves a change, showing it straight away and putting the old value back if it fails. */
export function useSaveOttoNotificationPrefs() {
  const queryClient = useQueryClient();
  const key = OTTO_QUERY_KEYS.notificationPrefs;
  return useMutation({
    mutationFn: saveOttoNotificationPrefs,
    onMutate: async (patch) => {
      await queryClient.cancelQueries({ queryKey: key });
      const previous = queryClient.getQueryData<OttoNotificationPrefs>(key);
      if (previous) queryClient.setQueryData(key, applyNotificationPrefsPatch(previous, patch));
      return { previous };
    },
    onError: (_error, _patch, context) => {
      if (context?.previous) queryClient.setQueryData(key, context.previous);
    },
    onSuccess: (saved) => queryClient.setQueryData(key, saved),
  });
}

/** The permission mode the person picked for Otto's own session. */
export function useOttoPermissionMode() {
  const enabled = useOttoEnabled();
  return useQuery({
    queryKey: OTTO_QUERY_KEYS.permissionMode,
    queryFn: getOttoPermissionMode,
    enabled,
  });
}

/** Saves the person's pick, showing it straight away and putting the old one back if it fails. */
export function useSaveOttoPermissionMode() {
  const queryClient = useQueryClient();
  const key = OTTO_QUERY_KEYS.permissionMode;
  return useMutation({
    mutationFn: saveOttoPermissionMode,
    onMutate: async (mode) => {
      await queryClient.cancelQueries({ queryKey: key });
      const previous = queryClient.getQueryData<OttoPermissionMode>(key);
      queryClient.setQueryData(key, mode);
      return { previous };
    },
    onError: (_error, _mode, context) => {
      if (context?.previous) queryClient.setQueryData(key, context.previous);
    },
    onSuccess: (saved) => queryClient.setQueryData(key, saved),
  });
}

/** Runs a "you do it" card's action as the person, then refreshes what it changes. */
export function useRunOttoPersonAction() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ action, text }: { action: OttoPersonAction; text?: string }) =>
      runOttoPersonAction(action, text),
    onSuccess: async (_, { action }) => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: OTTO_QUERY_KEYS.needsYou }),
        queryClient.invalidateQueries({ queryKey: ["factory", action.project.id] }),
      ]);
    },
  });
}

/** The person's rules and suggestion states, read once; writes update them in place. */
export function useOttoRules() {
  const enabled = useOttoEnabled();
  return useQuery({
    queryKey: OTTO_QUERY_KEYS.rules,
    queryFn: getOttoRules,
    enabled,
  });
}

/** Changes the loaded rules in place, so a write doesn't reread them. */
function updateLoadedRules(queryClient: QueryClient, update: (rules: OttoRules) => OttoRules) {
  queryClient.setQueryData<OttoRules>(OTTO_QUERY_KEYS.rules, (current) =>
    current === undefined ? current : update(current),
  );
}

export function useSnoozeSuggestion() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ suggestionId, choice }: { suggestionId: string; choice: SnoozeChoice }) =>
      snoozeSuggestion(suggestionId, snoozeUntil(choice), choice),
    onSuccess: (state, { suggestionId }) =>
      updateLoadedRules(queryClient, (rules) => ({
        ...rules,
        suggestions: { ...rules.suggestions, [suggestionId]: state },
      })),
  });
}

export function useDismissSuggestion() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (suggestionId: string) => dismissSuggestion(suggestionId),
    onSuccess: (state, suggestionId) =>
      updateLoadedRules(queryClient, (rules) => ({
        ...rules,
        suggestions: { ...rules.suggestions, [suggestionId]: state },
      })),
  });
}

export function useCreateOttoRule() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (rule: NewOttoRule) => createOttoRule(rule),
    onSuccess: (saved) =>
      updateLoadedRules(queryClient, (rules) => ({
        ...rules,
        rules: [...rules.rules, saved],
      })),
  });
}

export function useUpdateOttoRule() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: ({ ruleId, text }: { ruleId: string; text: string }) =>
      updateOttoRule(ruleId, text),
    onSuccess: (saved) =>
      updateLoadedRules(queryClient, (rules) => ({
        ...rules,
        rules: rules.rules.map((rule) => (rule.id === saved.id ? saved : rule)),
      })),
  });
}

export function useDeleteOttoRule() {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: (ruleId: string) => deleteOttoRule(ruleId),
    onSuccess: (_deleted, ruleId) =>
      updateLoadedRules(queryClient, (rules) => ({
        ...rules,
        rules: rules.rules.filter((rule) => rule.id !== ruleId),
      })),
  });
}

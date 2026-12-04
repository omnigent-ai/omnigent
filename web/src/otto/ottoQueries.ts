// React Query hooks over Otto's client (`ottoApi`), kept in their own module so tests
// can stub the client's functions.
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import {
  type SnoozeChoice,
  getOttoStatus,
  listNeedsYou,
  listOttoItems,
  markOttoSeen,
  sendToOtto,
  snoozeNeedsYou,
  snoozeUntil,
} from "./ottoApi";

export const OTTO_QUERY_KEYS = {
  status: ["otto", "status"] as const,
  needsYou: ["otto", "needs-you"] as const,
  items: (sessionId: string) => ["otto", "items", sessionId] as const,
};

/** Otto is off unless the server advertises the `assistant` feature. */
export function useOttoEnabled(): boolean {
  return isFeatureEnabled(useServerInfo(), "assistant");
}

export function useOttoStatus() {
  const enabled = useOttoEnabled();
  return useQuery({
    queryKey: OTTO_QUERY_KEYS.status,
    queryFn: getOttoStatus,
    enabled,
    refetchInterval: 30_000,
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

export function useOttoItems(sessionId: string | null) {
  return useQuery({
    queryKey: OTTO_QUERY_KEYS.items(sessionId ?? ""),
    queryFn: () => listOttoItems(sessionId ?? ""),
    enabled: sessionId !== null,
  });
}

export function useSendToOtto(sessionId: string | null) {
  const queryClient = useQueryClient();
  return useMutation({
    mutationFn: sendToOtto,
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
    mutationFn: ({ itemId, choice }: { itemId: string; choice: SnoozeChoice }) =>
      snoozeNeedsYou(itemId, snoozeUntil(choice), choice),
    onSuccess: async () => {
      await Promise.all([
        queryClient.invalidateQueries({ queryKey: OTTO_QUERY_KEYS.needsYou }),
        queryClient.invalidateQueries({ queryKey: OTTO_QUERY_KEYS.status }),
      ]);
    },
  });
}

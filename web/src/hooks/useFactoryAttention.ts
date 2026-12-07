// Factory's per-person attention feed shares its list and clearing state with the sidebar.
import { useCallback, useEffect, useRef, useSyncExternalStore } from "react";
import {
  useInfiniteQuery,
  useMutation,
  useQueryClient,
  type InfiniteData,
} from "@tanstack/react-query";
import { ApiError } from "@/lib/sessionsApi";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { getCurrentUserId, subscribeIdentity } from "@/lib/identity";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import { withBasePath } from "@/lib/basePath";
import { useRebasePath } from "@/lib/routing";
import {
  listFactoryAttention,
  clearFactoryAttention,
  clearFactoryAttentionBatch,
  type FactoryAttentionPage,
  type FactoryAttentionItem,
} from "@/lib/factoryApi";

type Pages = InfiniteData<FactoryAttentionPage, string | null>;

export function useFactoryAttention(
  identityReady: boolean,
  viewed?: { id: string },
  observeOnly = false,
) {
  const info = useServerInfo();
  const client = useQueryClient();
  const viewer = useSyncExternalStore(subscribeIdentity, getCurrentUserId, () => null);
  const rebasePath = useRebasePath();
  const scope = JSON.stringify([
    getOmnigentServerIdentity() ?? getOmnigentHostGeneration(),
    withBasePath(rebasePath("/")),
    viewer,
  ]);
  const key = ["factory-attention", scope] as const;
  const supported =
    client.getQueryData<Pages>(key)?.pages.every((page) => page.available !== false) ?? true;
  const enabled =
    identityReady &&
    info !== "loading" &&
    info.factory_available === true &&
    isFeatureEnabled(info, "factory") &&
    supported;
  const query = useInfiniteQuery({
    queryKey: key,
    queryFn: ({ pageParam }) => listFactoryAttention(pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    enabled: enabled && !observeOnly,
    staleTime: 10_000,
    refetchInterval: (state) => {
      const complete = state.state.data?.pages.at(-1)?.next_cursor === null;
      return !enabled || observeOnly || (state.state.status === "error" && !complete)
        ? false
        : 15_000;
    },
    retry: 1,
  });
  const pending = useRef(new Set<string>());
  const attempted = useRef(new Map<string, number>());
  const clear = useMutation({
    mutationKey: ["factory-attention-clear", scope],
    mutationFn: clearFactoryAttention,
    onMutate: (item) => {
      pending.current.add(item.message_id);
    },
    onSuccess: async (_result, item) => {
      await client.cancelQueries({ queryKey: key });
      client.setQueryData<Pages>(
        key,
        (old) =>
          old && {
            ...old,
            pages: old.pages.map((page) => ({
              ...page,
              data: page.data.filter(
                (row) => row.session_id !== item.session_id || row.message_id !== item.message_id,
              ),
            })),
          },
      );
    },
    onSettled: (_data, _error, item) => {
      pending.current.delete(item.message_id);
      void client.invalidateQueries({ queryKey: key });
    },
  });
  const bulk = useMutation({
    mutationFn: clearFactoryAttentionBatch,
    onSuccess: async (result, entries) => {
      await client.cancelQueries({ queryKey: key });
      const done = entries.filter(
        (item) =>
          !result.deferred.some(
            (row) => row.session_id === item.session_id && row.message_id === item.message_id,
          ),
      );
      client.setQueryData<Pages>(
        key,
        (old) =>
          old && {
            ...old,
            pages: old.pages.map((page) => ({
              ...page,
              data: page.data.filter(
                (item) =>
                  !done.some(
                    (row) =>
                      row.session_id === item.session_id && row.message_id === item.message_id,
                  ),
              ),
            })),
          },
      );
      void client.invalidateQueries({ queryKey: key });
    },
  });
  const { mutateAsync: clearBatch } = bulk;
  const acknowledgeMany = useCallback(
    async (targets: FactoryAttentionItem[]) => {
      if (!enabled) return { remaining: targets, retryAfterSeconds: 0 };
      for (let offset = 0; offset < Math.min(targets.length, 500); offset += 100) {
        const batch = targets.slice(offset, offset + 100);
        try {
          // Each bounded reply decides whether the next batch can proceed.
          // oxlint-disable-next-line no-await-in-loop -- Preserve the server's rate-limit boundary.
          const result = await clearBatch(batch);
          if (result.deferred.length)
            return {
              remaining: [
                ...batch.filter((item) =>
                  result.deferred.some(
                    (row) =>
                      row.session_id === item.session_id && row.message_id === item.message_id,
                  ),
                ),
                ...targets.slice(offset + 100),
              ],
              retryAfterSeconds: result.retry_after_seconds,
            };
        } catch (error) {
          const delay = error instanceof ApiError ? error.retryAfterMs : null;
          return {
            remaining: targets.slice(offset),
            retryAfterSeconds:
              delay !== null && Number.isFinite(delay) && delay >= 0 ? delay / 1000 : 1,
          };
        }
      }
      return { remaining: targets.slice(500), retryAfterSeconds: 0 };
    },
    [enabled, clearBatch],
  );
  const { mutate } = clear;
  const acknowledge = useCallback(
    (item: FactoryAttentionItem) => {
      if (
        enabled &&
        !pending.current.has(item.message_id) &&
        Date.now() - (attempted.current.get(item.message_id) ?? 0) >= 30_000
      ) {
        attempted.current.set(item.message_id, Date.now());
        mutate(item);
      }
    },
    [enabled, mutate],
  );
  const items = enabled
    ? [
        ...new Map(
          (query.data?.pages.flatMap((page) => page.data) ?? []).map((item) => [
            item.session_id,
            item,
          ]),
        ).values(),
      ]
    : [];
  const { hasNextPage, isFetchingNextPage, fetchNextPage, isError } = query;
  const pageCount = query.data?.pages.length ?? 0;
  // Five bounded pages cover this kind's hard cap of 500, including acknowledged markers.
  useEffect(() => {
    if (enabled && !observeOnly && !isError && hasNextPage && !isFetchingNextPage && pageCount < 5)
      void fetchNextPage();
  }, [enabled, observeOnly, isError, hasNextPage, isFetchingNextPage, pageCount, fetchNextPage]);
  const opened = items.find((item) => item.session_id === viewed?.id);
  useEffect(() => {
    if (!opened) return;
    const mark = () => {
      if (document.hasFocus()) acknowledge(opened);
    };
    mark();
    window.addEventListener("focus", mark);
    return () => window.removeEventListener("focus", mark);
  }, [opened, acknowledge]);
  return {
    ...query,
    items,
    acknowledge,
    acknowledgeMany,
    enabled,
    isLoading: enabled && query.isLoading,
    isError: enabled && query.isError,
    hasNextPage: enabled && query.hasNextPage,
  };
}

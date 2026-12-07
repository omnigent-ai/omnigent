// Factory's per-person attention feed shares its list and clearing state with the sidebar.
import { useCallback, useEffect, useRef, useSyncExternalStore } from "react";
import {
  useInfiniteQuery,
  useMutation,
  useQueryClient,
  type InfiniteData,
} from "@tanstack/react-query";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { getCurrentUserId, subscribeIdentity } from "@/lib/identity";
import { getOmnigentHostGeneration, getOmnigentServerIdentity } from "@/lib/host";
import { withBasePath } from "@/lib/basePath";
import { useRebasePath } from "@/lib/routing";
import {
  listFactoryAttention,
  clearFactoryAttention,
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
  const enabled = identityReady && info !== "loading" && info.factory_available === true;
  const query = useInfiniteQuery({
    queryKey: key,
    queryFn: ({ pageParam }) => listFactoryAttention(pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    enabled: enabled && !observeOnly,
    staleTime: 10_000,
    refetchInterval: observeOnly ? false : 15_000,
    retry: 1,
  });
  const pending = useRef(new Set<string>());
  const attempted = useRef(new Map<string, number>());
  const clear = useMutation({
    mutationKey: ["factory-attention-clear", scope],
    mutationFn: clearFactoryAttention,
    onMutate: async (item) => {
      pending.current.add(item.message_id);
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
  const { hasNextPage, isFetchingNextPage, fetchNextPage } = query;
  const pageCount = query.data?.pages.length ?? 0;
  // Five bounded pages cover this kind's hard cap of 500, including acknowledged markers.
  useEffect(() => {
    if (enabled && !observeOnly && hasNextPage && !isFetchingNextPage && pageCount < 5)
      void fetchNextPage();
  }, [enabled, observeOnly, hasNextPage, isFetchingNextPage, pageCount, fetchNextPage]);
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
    enabled,
    isLoading: enabled && query.isLoading,
    isError: enabled && query.isError,
    hasNextPage: enabled && query.hasNextPage,
  };
}

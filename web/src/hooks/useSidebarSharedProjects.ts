// The sidebar reads shared projects separately from the ownership-sensitive folder list.
import { useInfiniteQuery } from "@tanstack/react-query";
import { useMemo } from "react";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { listSharedFactoryProjects } from "@/lib/factoryApi";
import { PROJECTS_REFETCH_INTERVAL_MS } from "./useConversations";

export function useSidebarSharedProjects(enabled: boolean) {
  const info = useServerInfo();
  const available = enabled && info !== "loading" && info.factory_available === true;
  const query = useInfiniteQuery({
    queryKey: ["projects", "shared"],
    queryFn: async ({ pageParam }) => {
      const page = await listSharedFactoryProjects(pageParam);
      if (page.next_cursor !== null && page.next_cursor === pageParam)
        throw new Error("Shared project paging did not advance");
      return page;
    },
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    enabled: available,
    refetchInterval: PROJECTS_REFETCH_INTERVAL_MS,
    staleTime: 0,
    retry: false,
  });
  const projects = useMemo(
    () =>
      available && !query.isError ? (query.data?.pages.flatMap((page) => page.data) ?? []) : [],
    [available, query.isError, query.data],
  );
  return {
    ...query,
    projects,
    hasNextPage: available && query.hasNextPage,
    isError: available && query.isError,
  };
}

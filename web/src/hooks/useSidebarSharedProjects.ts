// The sidebar reads shared projects separately from the ownership-sensitive folder list.
import { useInfiniteQuery } from "@tanstack/react-query";
import { useMemo } from "react";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { listSharedFactoryProjects } from "@/lib/factoryApi";
import type { SidebarOwnerFilter } from "@/lib/sessionFilterPreferences";
import { ApiError } from "@/lib/sessionsApi";
import { PROJECTS_REFETCH_INTERVAL_MS } from "./useConversations";

export function useSidebarSharedProjects(owner: SidebarOwnerFilter | null) {
  const info = useServerInfo();
  const available =
    (owner === "all" || owner === "shared") &&
    info !== "loading" &&
    info.factory_available === true;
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
    refetchInterval: owner === "shared" ? PROJECTS_REFETCH_INTERVAL_MS : false,
    staleTime: 0,
    retry: false,
  });
  const keepCachedProjects =
    query.isFetchNextPageError && (!(query.error instanceof ApiError) || query.error.status >= 500);
  const projects = useMemo(
    () =>
      available && (!query.isError || keepCachedProjects)
        ? (query.data?.pages.flatMap((page) => page.data) ?? [])
        : [],
    [available, query.isError, keepCachedProjects, query.data],
  );
  return {
    ...query,
    projects,
    hasNextPage: available && query.hasNextPage,
    isError: available && query.isError,
  };
}

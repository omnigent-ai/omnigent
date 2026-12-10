import { useInfiniteQuery } from "@tanstack/react-query";
import { usePermissions, useSessionOwner } from "@/hooks/usePermissions";
import { useLoadedConversation } from "@/hooks/useSidebarData";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { factorySharesKey, listFactoryShares } from "@/lib/factoryApi";
import { getCurrentAuthorId } from "@/lib/identity";
import { isSessionSharedWithOthers } from "@/lib/permissionsApi";
import { isTempConvId } from "@/lib/tempConversationId";

/** Whether this session's user messages need attribution to other people. */
export function useSessionShared(sessionId: string | null, projectId?: string | null): boolean {
  const id = isTempConvId(sessionId) ? null : sessionId;
  const conversation = useLoadedConversation(id);
  const viewerId = getCurrentAuthorId();
  const { data: directOwner } = useSessionOwner(
    viewerId !== null && conversation?.owner == null ? id : null,
  );
  const owner = conversation?.owner ?? directOwner ?? null;
  const viewerOwnsSession = owner !== null && owner === viewerId;
  const { data: grants } = usePermissions(viewerOwnsSession && id ? { kind: "session", id } : null);
  const project = projectId === undefined ? (conversation?.project_id ?? null) : projectId;
  const info = useServerInfo();
  const projectSharingEnabled =
    viewerOwnsSession && project !== null && isFeatureEnabled(info, "factory");
  const { data: projectShares } = useInfiniteQuery({
    queryKey: factorySharesKey(project ?? ""),
    queryFn: ({ pageParam }) => listFactoryShares(project!, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    enabled: projectSharingEnabled,
    staleTime: Infinity,
    retry: false,
  });
  return (
    isSessionSharedWithOthers(owner, viewerId, grants) ||
    (projectSharingEnabled &&
      (projectShares?.pages.some((page) => page.data.some((share) => share.user_id !== viewerId)) ??
        false))
  );
}

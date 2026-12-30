import { useInfiniteQuery, useQuery } from "@tanstack/react-query";
import { usePermissions, useSessionOwner } from "@/hooks/usePermissions";
import { useLoadedConversation } from "@/hooks/useSidebarData";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { factorySharesKey, listFactoryShares } from "@/lib/factoryApi";
import { getCurrentAuthorId } from "@/lib/identity";
import { isSessionSharedWithOthers } from "@/lib/permissionsApi";
import { getProject } from "@/lib/projectsApi";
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
  // Share rows never list the project's owner, who can still post in its sessions.
  const projectRead = useQuery({
    queryKey: ["project", project],
    queryFn: () => getProject(project!),
    enabled: projectSharingEnabled,
    // Factory-off reads refresh on remount so a later opt-in and share can still show labels.
    staleTime: (query) => (query.state.data?.config?.factory?.enabled === true ? Infinity : 0),
    retry: false,
  });
  const ownerCanPost = projectRead.data?.shared === true;
  // A project the viewer doesn't own already answers the question, so skip its share rows.
  const { data: projectShares } = useInfiniteQuery({
    queryKey: factorySharesKey(project ?? ""),
    queryFn: ({ pageParam }) => listFactoryShares(project!, pageParam),
    initialPageParam: null as string | null,
    getNextPageParam: (page) => page.next_cursor,
    enabled:
      projectSharingEnabled &&
      !projectRead.isPending &&
      // A failed project read must not hide sharing the share rows can still show.
      (projectRead.isError || projectRead.data?.config?.factory?.enabled === true) &&
      !ownerCanPost,
    staleTime: Infinity,
    retry: false,
  });
  return (
    isSessionSharedWithOthers(owner, viewerId, grants) ||
    (projectSharingEnabled &&
      (ownerCanPost ||
        (projectShares?.pages.some((page) =>
          page.data.some((share) => share.user_id !== viewerId),
        ) ??
          false)))
  );
}

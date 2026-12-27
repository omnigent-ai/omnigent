// The Factory project a fenced-block card belongs to: that of the session whose reply holds it.

import { useQuery } from "@tanstack/react-query";
import { useScopedConversationId } from "@/components/chat/conversationScope";
import { useProjects } from "@/hooks/useConversations";
import { useSession } from "@/hooks/useSession";
import { factoryKeys, listSharedFactoryProjects } from "@/lib/factoryApi";
import { isRetryableRequestError } from "@/lib/queryRetry";
import { readFactorySettings, useFactoryFeature } from "@/projectHome/useFactoryProject";

/** A shared project's name, from the viewer's shared projects, page by page. */
export async function sharedProjectName(
  projectId: string,
  after: string | null = null,
  cursors = new Set<string>(),
): Promise<string | null> {
  const page = await listSharedFactoryProjects(after);
  const project = page.data.find((entry) => entry.id === projectId);
  if (project) return project.name;
  if (page.next_cursor === null) return null;
  if (cursors.has(page.next_cursor)) throw new Error("Shared project paging did not advance");
  cursors.add(page.next_cursor);
  return sharedProjectName(projectId, page.next_cursor, cursors);
}

/**
 * The project of the Factory role whose session is shown, as the viewer sees it: its
 * settings, its name, and whether the viewer owns it. Server info decides first, with no
 * request: with Factory off, or in any other session, `projectId` is `null`, nothing is
 * read, and a card shows its block as code.
 */
export function useFenceCardProject(chatSessionId?: string | null) {
  const featureOn = useFactoryFeature();
  const scopedId = useScopedConversationId();
  // A caller outside the chat's scope, such as its transcript, names the session instead.
  const sessionId = chatSessionId === undefined ? scopedId : chatSessionId;
  const { session, isLoading: sessionLoading } = useSession(featureOn ? sessionId : null);
  const projectId =
    featureOn && session?.labels?.["omnigent.project_identity_id"]
      ? (session.projectId ?? null)
      : null;
  const settings = useQuery({
    queryKey: factoryKeys.settings(projectId ?? ""),
    queryFn: () => readFactorySettings(projectId!),
    enabled: Boolean(projectId),
    staleTime: 30_000,
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
  });
  // Named as the ticket update cards name it: the viewer's own project, else a shared one.
  const projectsEnabled = Boolean(projectId) && settings.data?.enabled === true;
  const projects = useProjects({ enabled: projectsEnabled });
  const ownName = projects.data?.find((entry) => entry.id === projectId)?.name;
  const sharedEnabled = projectsEnabled && projects.isSuccess && !ownName;
  const shared = useQuery({
    queryKey: ["factory", projectId, "ticket-update-project-name"],
    queryFn: () => sharedProjectName(projectId!),
    enabled: sharedEnabled,
    staleTime: 30_000,
    retry: (failures, error) => failures < 3 && isRetryableRequestError(error),
  });
  return {
    projectId,
    /** The shown project role's session, or `null` outside one. */
    sessionId: projectId === null ? null : sessionId,
    settings,
    projectName: ownName ?? (shared.isError ? null : (shared.data ?? null)),
    owner: ownName !== undefined,
    // Each read counts only while a request is out (`isLoading`), so one paused while the
    // browser is offline leaves the block as code rather than loading.
    loading:
      (featureOn && sessionLoading) ||
      (projectId !== null && settings.isLoading) ||
      (projectsEnabled && projects.isLoading) ||
      (sharedEnabled && shared.isLoading),
  };
}

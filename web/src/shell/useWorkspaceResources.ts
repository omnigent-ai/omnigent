import { useCallback, useMemo } from "react";
import {
  findAgentTerminal,
  inventoryTerminals,
  terminalTabKey,
  useTerminals,
} from "@/hooks/useTerminals";
import {
  type WorkspaceChangedFile,
  useCancelUnserveableWorkspaceReads,
  useWorkspaceChangedFiles,
  useWorkspaceEnvironment,
} from "@/hooks/useWorkspaceChangedFiles";
import { canCommentLevel } from "@/lib/permissionsApi";

const NO_CHANGED_FILES: readonly WorkspaceChangedFile[] = [];

/** Shared discovery for the full-session shell and grid workspaces. */
export function useWorkspaceResources({
  sessionId,
  permissionLevel,
  shareWorkspaceFiles,
  workspace,
  terminalFirst = false,
  terminalPending = false,
}: {
  sessionId: string | undefined;
  permissionLevel: number | null;
  shareWorkspaceFiles?: boolean;
  /** The session's bound workspace, which chat links fall back to before the environment answers. */
  workspace?: string | null;
  terminalFirst?: boolean;
  terminalPending?: boolean;
}) {
  // Comment and up always browse files; Read only when the owner shares them.
  // Unknown levels stay permissive; the server enforces access.
  const canBrowseWorkspace = canCommentLevel(permissionLevel) || shareWorkspaceFiles === true;
  const environmentQuery = useWorkspaceEnvironment(sessionId, { enabled: canBrowseWorkspace });
  const changedFiles = useWorkspaceChangedFiles(sessionId, { enabled: canBrowseWorkspace });
  const changedPaths = useMemo(
    () => new Set(changedFiles.data?.data.map((file) => file.path)),
    [changedFiles.data],
  );
  const isChangedPath = useCallback((path: string) => changedPaths.has(path), [changedPaths]);
  // A cold load leaves retry chains no observer can stop; end them once liveness says offline.
  useCancelUnserveableWorkspaceReads(canBrowseWorkspace ? sessionId : undefined);
  const { terminals } = useTerminals(sessionId ?? null, { reconcileWhilePending: terminalPending });
  const agentTerminal = useMemo(() => findAgentTerminal(terminals), [terminals]);
  // Hide the agent terminal from shells only when it has its own Terminal view.
  const openTerminals = useMemo(
    () => inventoryTerminals(terminals, terminalFirst).map(terminalTabKey),
    [terminals, terminalFirst],
  );
  return {
    canBrowseWorkspace,
    environmentQuery,
    // Until the environment answers (an asleep host), the server reports the bound workspace as root.
    pendingWorkspaceRoot:
      canBrowseWorkspace && !environmentQuery.data && workspace?.startsWith("/") ? workspace : null,
    showFilesPanel: canBrowseWorkspace && environmentQuery.data?.available !== false,
    changedCount: changedFiles.data?.data.length ?? 0,
    changedFiles: changedFiles.data?.data ?? NO_CHANGED_FILES,
    isChangedPath,
    terminals,
    agentTerminal,
    openTerminals,
  };
}

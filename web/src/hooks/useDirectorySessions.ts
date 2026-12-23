import type { Conversation } from "./useConversations";
import { useSidebarDataSelector } from "./useSidebarData";

/** The fields a directory-conflict check reads from an owned session row. */
export type DirectorySession = Pick<Conversation, "id" | "host_id" | "workspace" | "runner_id">;

const sameDirectorySessions = (
  a: DirectorySession[] | undefined,
  b: DirectorySession[] | undefined,
) =>
  a === b ||
  (a !== undefined &&
    b !== undefined &&
    a.length === b.length &&
    a.every(
      (row, index) =>
        row.id === b[index]!.id &&
        row.host_id === b[index]!.host_id &&
        row.workspace === b[index]!.workspace &&
        row.runner_id === b[index]!.runner_id,
    ));

// Best-effort directory warnings use loaded owned sessions, including pagination.
// Reading this cache never requests more sessions or activates Shared. A title or
// status update keeps the same list, so its readers skip that render.
export function useDirectorySessions(enabled: boolean) {
  const data = useSidebarDataSelector((sidebar): DirectorySession[] | undefined => {
    if (!sidebar) throw new Error("SidebarDataProvider is required");
    return enabled ? sidebar.mine.data?.pages.flatMap((page) => page.data) : undefined;
  }, sameDirectorySessions);
  return { data };
}

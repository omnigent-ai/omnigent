import { useMemo } from "react";

import { type Comment, useComments } from "@/hooks/useComments";
import { isFileComment } from "@/lib/localReviewComments";

/**
 * The draft comments Address All sends from `path`'s view: its open ones and other files'
 * drafts, with how many files they span. Until both lists load, a send would skip some: none.
 */
export function useAddressableComments(
  sessionId: string,
  path: string,
  openComments: readonly Comment[],
  fileCommentsLoaded: boolean,
): { ids: string[]; fileCount: number } {
  const sessionCommentsQuery = useComments(sessionId);
  return useMemo(() => {
    if (!fileCommentsLoaded || !sessionCommentsQuery.data) return { ids: [], fileCount: 0 };
    const ids = new Set(openComments.map((c) => c.id));
    const paths = new Set(openComments.length > 0 ? [path] : []);
    for (const c of sessionCommentsQuery.data) {
      if (isFileComment(c) && c.status === "draft" && c.path !== path) {
        ids.add(c.id);
        paths.add(c.path);
      }
    }
    return { ids: [...ids], fileCount: paths.size };
  }, [openComments, fileCommentsLoaded, sessionCommentsQuery.data, path]);
}

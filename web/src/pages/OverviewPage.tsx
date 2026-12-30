// The Overview: the viewer's own sessions, from every project and unfiled, on one status board.

import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { SparklesIcon } from "lucide-react";
import { PageScroll } from "@/components/PageScroll";
import { Button } from "@/components/ui/button";
import { useProjects, type Conversation } from "@/hooks/useConversations";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useMainSession } from "@/hooks/useMainSession";
import { useSidebarData, type SidebarListQuery } from "@/hooks/useSidebarData";
import { useDocumentTitle } from "@/lib/documentTitle";
import { useNavigate } from "@/lib/routing";
import { hasSessionDraft, setSessionDraft } from "@/lib/sessionDrafts";
import { BoardQuickView, useBoardQuickView } from "@/projectHome/BoardQuickView";
import { ProjectBoardSearch, useProjectBoardSearchStore } from "@/projectHome/ProjectHomeHeader";
import { projectSessionPanelSearch } from "@/projectHome/projectHomeNavigation";
import { KanbanBoard } from "@/projectHome/ProjectKanbanBoard";
import { OVERVIEW_BRIEF_REQUEST } from "./overviewBrief";

/** How many sessions opening the Overview asks for; the board's Load more reads further. */
const OVERVIEW_SESSION_LIMIT = 200;
/** Page reads one visit starts by itself, however often the list has to start over. */
const OVERVIEW_READ_LIMIT = 10;

/**
 * Reads further pages one at a time, up to the limits. A failed page ends it: `isError` stays set.
 * `requested` is how many sessions were asked for; pages also bring those sessions' families.
 */
function useLoadOverviewSessions(
  { hasNextPage, isError, isFetching }: SidebarListQuery,
  requested: number,
  loadMore: () => unknown,
) {
  const reads = useRef(0);
  const wantsMore = hasNextPage && !isError && !isFetching && requested < OVERVIEW_SESSION_LIMIT;
  useEffect(() => {
    if (!wantsMore || reads.current >= OVERVIEW_READ_LIMIT) return;
    reads.current += 1;
    loadMore();
  }, [wantsMore, requested, loadMore]);
}

export function OverviewPage() {
  useDocumentTitle("Overview");
  const isMobile = useIsMobileViewport();
  const navigate = useNavigate();
  const { mine } = useSidebarData();
  const { data: projects } = useProjects();
  const { state: mainSession, query: mainSessionQuery } = useMainSession();
  const { panelSessionId, closePanel } = useBoardQuickView(isMobile);
  const searchQuery = useProjectBoardSearchStore((state) => state.query);
  const setSearchQuery = useProjectBoardSearchStore((state) => state.setQuery);
  // Each visit starts unfiltered, like a project's board.
  useEffect(() => () => setSearchQuery(""), [setSearchQuery]);

  const rows = useMemo(
    () => (mine.data?.pages ?? []).flatMap((page) => page.data).filter((row) => !row.archived),
    [mine.data],
  );
  const { fetchNextPage } = mine;
  // The header reports a failed page, so its rejection ends here.
  const loadMore = useCallback(() => fetchNextPage().catch(() => {}), [fetchNextPage]);
  useLoadOverviewSessions(mine, mine.data?.windowSize ?? 0, loadMore);

  const projectNames = useMemo(
    () => new Map((projects ?? []).map((project) => [project.id, project.name])),
    [projects],
  );
  const projectNameOf = useCallback(
    ({ project_id }: Conversation) => (project_id && projectNames.get(project_id)) || null,
    [projectNames],
  );

  // Remounts the quick view, so a draft given to an open Main session shows in its composer.
  const [briefs, setBriefs] = useState(0);
  const briefMe = () => {
    // Phones have no room beside the board, so they start a new session.
    const mainSessionId = isMobile ? null : mainSession?.session_id;
    if (!mainSessionId) {
      navigate(`/?${new URLSearchParams({ prompt: OVERVIEW_BRIEF_REQUEST })}`);
      return;
    }
    if (!hasSessionDraft(mainSessionId)) {
      setSessionDraft(mainSessionId, { text: OVERVIEW_BRIEF_REQUEST, files: [] });
    }
    setBriefs((count) => count + 1);
    navigate(projectSessionPanelSearch(mainSessionId));
  };

  const status = mine.data !== undefined ? "ready" : mine.isError ? "error" : "pending";
  return (
    <PageScroll
      className="overflow-hidden"
      maxWidthClassName="max-w-none"
      contentClassName="flex h-full flex-col"
      extraBottom="0px"
    >
      <header className="flex shrink-0 flex-wrap items-center gap-3 px-4 pb-3">
        <h1 className="text-lg font-semibold">Overview</h1>
        <ProjectBoardSearch />
        <Button
          type="button"
          variant="outline"
          size="sm"
          // Until the Main session is known, the click can't tell where to go.
          disabled={mainSessionQuery.isLoading}
          onClick={briefMe}
        >
          <SparklesIcon />
          Brief me
        </Button>
        {status === "ready" && mine.isError && (
          <p role="alert" className="text-sm text-muted-foreground">
            Some sessions couldn’t be loaded.
          </p>
        )}
        {status === "ready" && !mine.isError && mine.hasNextPage && (
          <p className="text-sm text-muted-foreground">
            {rows.length} sessions loaded. Load more to see older ones.
          </p>
        )}
      </header>
      <div className="relative flex min-h-0 min-w-0 flex-1">
        <KanbanBoard
          rows={rows}
          label="Overview board"
          status={status}
          loadErrorLabel="Couldn’t load your sessions."
          onRetry={() => void mine.refetch()}
          paging={{ ...mine, fetchNextPage: loadMore }}
          searchQuery={searchQuery}
          projectNameOf={projectNameOf}
          overview
          quickViewHref={isMobile ? undefined : projectSessionPanelSearch}
          selectedSessionId={panelSessionId}
          onCloseQuickView={closePanel}
        />
        {panelSessionId !== null && (
          <BoardQuickView key={briefs} sessionId={panelSessionId} onClose={closePanel} />
        )}
      </div>
    </PageScroll>
  );
}

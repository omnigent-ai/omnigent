// The Overview: the viewer's own sessions, from every project and unfiled, on one status board.

import { useCallback, useEffect, useMemo, useState } from "react";
import { SparklesIcon } from "lucide-react";
import { usePendingApprovalItems } from "@/components/approvals/pendingApprovals";
import { PageScroll } from "@/components/PageScroll";
import { Button } from "@/components/ui/button";
import { useProjects, type Conversation } from "@/hooks/useConversations";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import { useMainSession } from "@/hooks/useMainSession";
import { useSidebarData, type SidebarListQuery } from "@/hooks/useSidebarData";
import { approvalActionSummary } from "@/lib/approvalSubject";
import { askUserQuestionPayloadOf } from "@/lib/askUserQuestion";
import { useDocumentTitle } from "@/lib/documentTitle";
import type { InboxItem } from "@/lib/inbox";
import { useNavigate } from "@/lib/routing";
import { hasSessionDraft, setSessionDraft } from "@/lib/sessionDrafts";
import { BoardQuickView, useBoardQuickView } from "@/projectHome/BoardQuickView";
import { ProjectBoardSearch, useProjectBoardSearchStore } from "@/projectHome/ProjectHomeHeader";
import { projectSessionPanelSearch } from "@/projectHome/projectHomeNavigation";
import { KanbanBoard, type WaitingPrompt } from "@/projectHome/ProjectKanbanBoard";
import { OVERVIEW_BRIEF_REQUEST } from "./overviewBrief";

/** How many sessions opening the Overview loads; the board's Load more reads further. */
const OVERVIEW_SESSION_LIMIT = 200;

/** Reads further pages one at a time, up to the limit. A failed page ends it: `isError` stays set. */
function useLoadOverviewSessions(list: SidebarListQuery, loaded: number) {
  const { hasNextPage, isError, isFetching, fetchNextPage } = list;
  const wantsMore = hasNextPage && !isError && !isFetching && loaded < OVERVIEW_SESSION_LIMIT;
  useEffect(() => {
    if (wantsMore) void Promise.resolve(fetchNextPage()).catch(() => {});
  }, [wantsMore, loaded, fetchNextPage]);
}

/** What each waiting session asks: its newest prompt, and how many more wait. */
function waitingPromptsBySession(items: InboxItem[]): Map<string, WaitingPrompt> {
  const prompts = new Map<string, WaitingPrompt>();
  for (const { row, elicitation } of items) {
    const shown = prompts.get(row.id);
    if (shown) {
      shown.more += 1;
      continue;
    }
    const text =
      askUserQuestionPayloadOf(elicitation)?.questions[0]?.question ??
      approvalActionSummary(elicitation) ??
      elicitation.message;
    prompts.set(row.id, { text: text.replaceAll("**", ""), more: 0 });
  }
  return prompts;
}

export function OverviewPage() {
  useDocumentTitle("Overview");
  const isMobile = useIsMobileViewport();
  const navigate = useNavigate();
  const { mine } = useSidebarData();
  const { data: projects } = useProjects();
  const { state: mainSession } = useMainSession();
  const { panelSessionId, closePanel } = useBoardQuickView(isMobile);
  const searchQuery = useProjectBoardSearchStore((state) => state.query);
  const setSearchQuery = useProjectBoardSearchStore((state) => state.setQuery);
  // Each visit starts unfiltered, like a project's board.
  useEffect(() => () => setSearchQuery(""), [setSearchQuery]);

  const rows = useMemo(
    () => (mine.data?.pages ?? []).flatMap((page) => page.data).filter((row) => !row.archived),
    [mine.data],
  );
  useLoadOverviewSessions(mine, rows.length);
  const waitingPrompts = waitingPromptsBySession(usePendingApprovalItems(rows).items);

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
        <Button type="button" variant="outline" size="sm" onClick={briefMe}>
          <SparklesIcon />
          Brief me
        </Button>
        {mine.hasNextPage && (
          <p className="text-sm text-muted-foreground">
            Showing your {rows.length} most recent sessions
          </p>
        )}
      </header>
      {status === "ready" && rows.length === 0 && !mine.hasNextPage ? (
        <p className="px-4 text-muted-foreground">
          You have no sessions yet. Start one from New session.
        </p>
      ) : (
        <div className="relative flex min-h-0 min-w-0 flex-1">
          <KanbanBoard
            rows={rows}
            label="Overview board"
            status={status}
            loadErrorLabel="Couldn’t load your sessions."
            onRetry={() => void mine.refetch?.()}
            paging={mine}
            searchQuery={searchQuery}
            projectNameOf={projectNameOf}
            overview
            waitingPrompts={waitingPrompts}
            quickViewHref={isMobile ? undefined : projectSessionPanelSearch}
            selectedSessionId={panelSessionId}
            onCloseQuickView={closePanel}
          />
          {panelSessionId !== null && (
            <BoardQuickView key={briefs} sessionId={panelSessionId} onClose={closePanel} />
          )}
        </div>
      )}
    </PageScroll>
  );
}

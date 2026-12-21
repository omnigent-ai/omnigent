// The body of a Files, Changes or pull request tab in the workspace sidebar. Each
// renders its view from the tab's place and turns clicks inside it into in-tab steps
// (onNavigate) or opens elsewhere (onOpen), so Back returns and the tab's title always
// follows what it shows.

import { SearchIcon } from "lucide-react";
import { useQuery } from "@tanstack/react-query";
import { lazy, Suspense, useCallback, useEffect, useMemo, useRef } from "react";

import { Button } from "@/components/ui/button";
import { CompactShortcutKeys } from "@/components/ui/kbd";
import { cn } from "@/lib/utils";
import { shortcutKeys } from "@/lib/shortcuts/registry";
import { requestFileFinder, useFileFinderAvailable } from "@/store/fileFinder";
import { useShowIgnoredFiles, writeShowIgnoredFiles } from "@/lib/filesTreeIgnoredPreferences";
import type { ChangedSort } from "@/lib/changedSort";
import { LEVEL_EDIT } from "@/lib/permissionsApi";
import type { CommentSelectionRequest } from "@/shell/commentSelectionHandoff";
import { rememberBrowseLocation } from "@/shell/filesPane/browseLocations";
import { useFilesTreePageCommands } from "@/shell/fileTree/useFilesTreePageCommands";
import { useFilesTreeShowRequests } from "@/shell/fileTree/treeRoot";
import { isFilePositionPending } from "@/shell/filePositionState";
import type { FilePosition } from "@/shell/FileViewerContext";
import { PullRequestPanel } from "@/shell/PullRequestPanel";
import { PullRequestPageBody } from "@/pullRequestPage/PullRequestPageBody";
import { usePullRequestsV2 } from "@/lib/workspaceSurfaces";
import {
  fetchSessionPullRequests,
  sessionPullRequestsKey,
  storesSessionPullRequests,
} from "@/hooks/useSessionPullRequests";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isTempConvId } from "@/lib/tempConversationId";
import { onlyLinkedPullRequest } from "./pullRequestListBeside";
import { ReviewFilterMemoryScope } from "@/components/diff-review/reviewFilterMemory";

import type { OpenOptions } from "../planOpen";
import type { TabLanding } from "../workspaceTabsStore";
import {
  WORKSPACE_SIDEBAR_LAYOUT,
  WorkspaceSidebarLayout,
  WorkspaceSidebarToggle,
  useWorkspaceSidebarWidth,
  useWorkspaceSidebar,
} from "../WorkspaceSidebarLayout";
import type { LineRange, WorkspaceLink, WorkspacePlace } from "../workspacePlace";
import {
  changedFileEdited,
  changedFileViewed,
  changesComparisonShown,
  changesDefaultComparison,
  changesFileInNewTab,
  changesOverview,
  fileTabFileChosen,
  fileViewDiffRequested,
  allPullRequestsChosen,
  pullRequestChosen,
  pullRequestSectionChosen,
  shownPullRequestPlace,
  treeFileChosen,
  unshownPullRequestParts,
  type ChangesPlace,
  type FilesPlace,
  type PlaceViewAction,
  type PullRequestPlace,
} from "./placeViewActions";
import { FILES_TREE_WIDTH } from "./filesTreeWidth";
import { FilesPageTree } from "./FilesPageTree";
import { useFilesTreeOptionCommands } from "./filesTreeOptions";
import { type FilesPageLeaveGuard, FilesPageViewer } from "./FilesPageViewer";
import {
  HIDE_FILES_TREE_LABEL,
  SHOW_FILES_TREE_LABEL,
  useFilesTreeToggleCommand,
} from "./useFilesTreeToggleCommand";

// Loaded only with Pull Requests v2 on, so the new page's code never reaches a client without it.
const RoutedPullRequestPlaceView = lazy(() => import("./RoutedPullRequestPlaceView"));

// Loaded only where the Diffs tab setting picks Changes review, with the review it shares.
const ChangesReview = lazy(() =>
  import("@/shell/ChangesReview").then((module) => ({ default: module.ChangesReview })),
);

/** Changed-file list settings the sidebar keeps, shared with the Classic panels. */
export interface PlaceViewFileSettings {
  sort: ChangedSort;
  onSortChange: (sort: ChangedSort) => void;
  showHidden: boolean;
  onShowHiddenChange: (showHidden: boolean) => void;
  permissionLevel?: number | null;
}

export interface WorkspacePlaceViewProps {
  conversationId: string;
  /** The tab showing this place. */
  tabId: string;
  place: FilesPlace | ChangesPlace | PullRequestPlace;
  /** How the tab last landed on `place`, by a step, a link or an open. */
  landing?: TabLanding;
  /**
   * This is a Files tab, which browses with its tree; a session can have several. Other file
   * tabs show just their file, so a tree click can't land in a different tab.
   */
  filesTab: boolean;
  /** The tab is selected and the sidebar is open. */
  active: boolean;
  /** Whether app-wide shortcuts and ⌘K rows act here, as the panel's keyboard target. */
  keyboardTarget?: boolean;
  /** Move this tab to `place`: a step in its history, or a correction with `replace`. */
  /** Resolves whether the tab moved there; unsaved edits the reader keeps hold it where it is. */
  onNavigate: (place: WorkspacePlace, options: { replace: boolean }) => Promise<boolean>;
  /** Open a place elsewhere through the tab store's open rules. */
  onOpen: (link: WorkspaceLink, options: OpenOptions) => void;
  /** Open a file to start a comment on a selection made here, such as in the Changes review. */
  onCommentOnFile?: (request: CommentSelectionRequest) => void;
  files: PlaceViewFileSettings;
  /** A citation's position for a file, which the tab's request gives; else the place's line. */
  position?: FilePosition;
  /** Registers the question the tab asks before it leaves a file's unsaved edits. */
  registerLeaveGuard?: (guard: FilesPageLeaveGuard) => () => void;
}

/** Places this view renders; the sidebar renders the others itself. */
export function isPlaceViewPlace(place: WorkspacePlace): place is WorkspacePlaceViewProps["place"] {
  return (
    place.kind === "files" ||
    place.kind === "changes" ||
    place.kind === "pulls" ||
    place.kind === "pull"
  );
}

function useRunAction(
  onNavigate: WorkspacePlaceViewProps["onNavigate"],
  onOpen: WorkspacePlaceViewProps["onOpen"],
) {
  return useCallback(
    (action: PlaceViewAction) => {
      if (action.type === "navigate") onNavigate(action.place, { replace: action.replace });
      else if (action.type === "open") onOpen(action.link, action.options);
    },
    [onNavigate, onOpen],
  );
}

/** Remembers, per device, whether the Files tab docks its tree. */
const FILES_TREE_VISIBLE_STORAGE_KEY = "omnigent:files-tree-visible";
/** The same for a file tab, opened on one file, which starts without the tree. */
const FILE_TAB_TREE_VISIBLE_STORAGE_KEY = "omnigent:file-tab-tree-visible";

/** One position object per line range, so the viewer reveals a citation once. */
function usePosition(line: LineRange | undefined): FilePosition | undefined {
  const start = line?.start;
  const end = line?.end;
  const column = line?.column;
  return useMemo(
    () =>
      start === undefined
        ? undefined
        : {
            line: start,
            ...(end !== undefined ? { endLine: end } : {}),
            ...(column !== undefined ? { column } : {}),
          },
    [start, end, column],
  );
}

export function WorkspacePlaceView(props: WorkspacePlaceViewProps) {
  // With Pull Requests v2, each tab's reviews keep their filters as the tab moves away and back.
  const filterMemoryScope = usePullRequestsV2()
    ? `${props.conversationId}\u0000${props.tabId}`
    : null;
  return (
    <ReviewFilterMemoryScope.Provider value={filterMemoryScope}>
      <PlaceView {...props} />
    </ReviewFilterMemoryScope.Provider>
  );
}

function PlaceView(props: WorkspacePlaceViewProps) {
  switch (props.place.kind) {
    case "files":
      return <FilesPlaceView {...props} place={props.place} />;
    case "changes":
      return <ChangesPlaceView {...props} place={props.place} />;
    default:
      return <PullRequestPlaceView {...props} place={props.place} />;
  }
}

/**
 * The new PR page with Pull Requests v2 on, where the session's route serves the PR methods;
 * else the classic one. Neither shows while the route is asked, so nothing flashes.
 */
function PullRequestPlaceView(props: WorkspacePlaceViewProps & { place: PullRequestPlace }) {
  const pullRequestsV2 = usePullRequestsV2();
  const holding = useOnlyPullRequestOpens(
    props.conversationId,
    props.place,
    pullRequestsV2,
    props.active,
    props.onNavigate,
  );
  const pending = (
    <div className="flex min-h-0 flex-1" data-testid="workspace-pull-request-place" />
  );
  // The list waits for the session's PRs, so it never shows before its only PR replaces it.
  if (holding) return pending;
  if (!pullRequestsV2) return <ClassicPullRequestPlaceView {...props} />;
  return (
    <Suspense fallback={pending}>
      <RoutedPullRequestPlaceView
        {...props}
        classic={ClassicPullRequestPlaceView}
        pending={pending}
      />
    </Suspense>
  );
}

/**
 * The list a person didn't ask for moves to the session's only pull request, as the classic
 * panel opens one PR's details: in place, so Back leaves the app as from any first page. It's
 * decided once a visit, on the list's first answer, so a list on screen never moves away. A tab
 * in the background decides once it shows, and keeps what it decided while it's hidden.
 *
 * @returns Whether the list waits: for that answer, or for the move to its only PR.
 */
function useOnlyPullRequestOpens(
  conversationId: string,
  place: PullRequestPlace,
  enabled: boolean,
  active: boolean,
  onNavigate: WorkspacePlaceViewProps["onNavigate"],
): boolean {
  // A visit to a list nobody asked for; leaving it, not hiding it, forgets what it decided.
  const listing = enabled && place.kind === "pulls" && place.chosen !== true;
  // undefined: not decided yet; null: the list; a URL: its only PR.
  const decided = useRef<string | null | undefined>(undefined);
  if (!listing) decided.current = undefined;
  const deciding = listing && active && decided.current === undefined;
  const sessionId = isTempConvId(conversationId) ? undefined : conversationId;
  const serverStores = storesSessionPullRequests(useServerInfo());
  const reads = deciding && !!sessionId && serverStores;
  // The server's list, branch-inferred PRs included, under the key the list itself reads.
  const query = useQuery({
    queryKey: sessionPullRequestsKey(sessionId),
    queryFn: () => fetchSessionPullRequests(sessionId!),
    enabled: reads,
    staleTime: 30_000,
  });
  if (deciding) {
    if (!reads || query.isError) decided.current = null;
    // A list the server hasn't imported in full may hold more: it stays the list.
    else if (query.data) {
      decided.current = query.data.synced
        ? onlyLinkedPullRequest(query.data.prs.map((pr) => pr.url))
        : null;
    }
  }
  const only = listing ? decided.current : undefined;
  const latestNavigate = useRef(onNavigate);
  latestNavigate.current = onNavigate;
  useEffect(() => {
    if (!only) return;
    latestNavigate.current(
      { kind: "pull", url: only, view: "summary", list: true, app: true },
      { replace: true },
    );
  }, [only]);
  // A hidden tab that hasn't decided shows its list until it shows and decides.
  return listing && (typeof only === "string" || (active && only === undefined));
}

function FilesPlaceView({
  conversationId,
  tabId,
  place,
  active,
  onNavigate,
  onOpen,
  files,
  position,
  registerLeaveGuard,
  filesTab,
  keyboardTarget = true,
}: WorkspacePlaceViewProps & { place: FilesPlace }) {
  // A visible place shows its file; only the keyboard target's answers its chords and ⌘K rows.
  const commandsActive = active && keyboardTarget;
  const run = useRunAction(onNavigate, onOpen);
  const placePosition = usePosition(place.line);
  const shownPosition = position ?? placePosition;
  // With no file open, the tree always shows, and a narrow Files tab is the tree itself.
  const tree = useWorkspaceSidebar(
    filesTab ? FILES_TREE_VISIBLE_STORAGE_KEY : FILE_TAB_TREE_VISIBLE_STORAGE_KEY,
    { alwaysShown: place.path === undefined, hiddenByDefault: !filesTab },
  );
  const treeWidth = useWorkspaceSidebarWidth(tree, FILES_TREE_WIDTH);
  useFilesTreeToggleCommand(tree, commandsActive && !tree.alwaysShown);
  const goToFileKeys = shortcutKeys("palette.files");
  const fileFinderAvailable = useFileFinderAvailable(conversationId);
  // ⌘K reveals the file and roots the tree from here, so both stay while it is hidden.
  useFilesTreePageCommands({
    conversationId,
    activePath: place.path ?? null,
    showHidden: files.showHidden,
    enabled: commandsActive,
  });
  useFilesTreeShowRequests(active ? conversationId : undefined, tree.show);
  // Git-ignored files are a per-device choice of the Files tree, beside the panel's settings.
  const showIgnored = useShowIgnoredFiles();
  const treeOptions = { ...files, showIgnored, onShowIgnoredChange: writeShowIgnoredFiles };
  useFilesTreeOptionCommands(treeOptions, commandsActive);
  // Every Files place, the Files tab or a file tab, shows the same tree beside its file; the
  // tree's options sit in its own header.
  const treeToggle = (
    <WorkspaceSidebarToggle
      state={tree}
      showLabel={SHOW_FILES_TREE_LABEL}
      hideLabel={HIDE_FILES_TREE_LABEL}
    />
  );
  // A file picked in the tree or the breadcrumbs: a file tab steps to it, the Files tab opens it.
  const openPickedFile = (path: string, options?: { newTab?: boolean }) =>
    run(
      filesTab || options?.newTab
        ? treeFileChosen(path, { newTab: options?.newTab, tabId })
        : fileTabFileChosen(place, path),
    );
  // In the Files tab, the path's root closes the file for the list of every file, from the
  // working folder, once it leaves; a reader may keep the unsaved edits it would leave instead.
  const showAllFiles = async () => {
    if (await onNavigate({ kind: "files" }, { replace: false })) {
      rememberBrowseLocation(conversationId, null);
    }
  };
  return (
    <WorkspaceSidebarLayout
      data-testid="workspace-files-place"
      state={tree}
      resize={treeWidth}
      sidebarLabel="Workspace files"
      sidebar={
        <FilesPageTree
          conversationId={conversationId}
          active={active}
          commandsActive={commandsActive}
          activePath={place.path}
          sort={files.sort}
          onSortChange={files.onSortChange}
          showHidden={files.showHidden}
          onShowHiddenChange={files.onShowHiddenChange}
          showIgnored={showIgnored}
          onShowIgnoredChange={writeShowIgnoredFiles}
          onFileSelect={(path, options) => {
            tree.dismissPopover();
            openPickedFile(path, options);
          }}
        />
      }
    >
      {place.path === undefined ? (
        // The tree's own header is the page's toolbar; a tree across the page leaves no room
        // for anything beside it.
        <div className={cn("flex flex-col bg-background", WORKSPACE_SIDEBAR_LAYOUT.page)}>
          {!tree.fills && (
            <div
              className={cn(
                "flex flex-col items-center justify-center gap-1 px-6 text-center",
                WORKSPACE_SIDEBAR_LAYOUT.content,
              )}
            >
              <p className="text-ui font-medium text-foreground">Open a file</p>
              <p className="text-ui text-muted-foreground">
                Pick a file in the tree, or search for one.
              </p>
              <Button
                type="button"
                variant="outline"
                size="sm"
                className="mt-2"
                disabled={!fileFinderAvailable}
                onClick={() => requestFileFinder(conversationId)}
              >
                <SearchIcon />
                Go to file
                {goToFileKeys.length > 0 ? <CompactShortcutKeys keys={goToFileKeys} /> : null}
              </Button>
            </div>
          )}
        </div>
      ) : (
        <FilesPageViewer
          key={place.path}
          conversationId={conversationId}
          path={place.path}
          position={shownPosition}
          active={active}
          toolbarTrailing={treeToggle}
          registerLeaveGuard={registerLeaveGuard}
          permissionLevel={files.permissionLevel}
          commentId={place.comment}
          onOpenComment={(comment) =>
            onNavigate({ kind: "files", path: place.path, comment }, { replace: false })
          }
          onOpenFile={(path) => openPickedFile(path)}
          onShowAllFiles={filesTab ? showAllFiles : undefined}
          // A Files tab closes its file back to the tree; another file tab goes to the Files tab
          // used last.
          onClose={() =>
            filesTab
              ? onNavigate({ kind: "files" }, { replace: false })
              : onOpen({ place: { kind: "files" } }, { opener: "user" })
          }
          onShowChanges={() =>
            run(
              fileViewDiffRequested(
                place,
                true,
                place.path!,
                isFilePositionPending(shownPosition) ? shownPosition : undefined,
              ),
            )
          }
        />
      )}
    </WorkspaceSidebarLayout>
  );
}

/** The Diffs tab: Changes review over every changed file. */
function ChangesPlaceView({
  conversationId,
  place,
  active,
  onNavigate,
  onOpen,
  onCommentOnFile,
  files,
  position,
  landing,
}: WorkspacePlaceViewProps & { place: ChangesPlace }) {
  const run = useRunAction(onNavigate, onOpen);
  const range = place.range;
  // A link's own request when there is one, so citing a line again reveals it again.
  const linePosition = usePosition(place.line);
  const revealPosition = position ?? linePosition;
  // As the file viewer decides: no level, in single-user mode, edits.
  const canEditFiles = files.permissionLevel == null || files.permissionLevel >= LEVEL_EDIT;
  return (
    <div className="flex min-h-0 flex-1 flex-col" data-testid="workspace-changes-place">
      <Suspense fallback={null}>
        <ChangesReview
          conversationId={conversationId}
          revealPath={place.path}
          revealPosition={revealPosition}
          requestedRange={
            range ? { base: range.base, head: range.head ?? "Working Copy" } : undefined
          }
          comparison={
            place.comparison ??
            (range ? { kind: "typed", base: range.base, head: range.head ?? "" } : undefined)
          }
          comparisonRoot={place.comparisonRoot ?? null}
          onComparisonShown={(shown, options) => run(changesComparisonShown(place, shown, options))}
          landing={landing}
          active={active}
          sort={files.sort}
          onViewFile={(path) => run(changedFileViewed(path))}
          onShowAllChanges={() => run(changesOverview(place))}
          onShowDefaultComparison={() => run(changesDefaultComparison(place))}
          onCommentOnFile={onCommentOnFile}
          onOpenFileInNewTab={(path, options) => run(changesFileInNewTab(place, path, options))}
          onEditFile={canEditFiles ? (path, line) => run(changedFileEdited(path, line)) : undefined}
        />
      </Suspense>
    </div>
  );
}

function ClassicPullRequestPlaceView({
  conversationId,
  place,
  active,
  onNavigate,
  onOpen,
}: WorkspacePlaceViewProps & { place: PullRequestPlace }) {
  const run = useRunAction(onNavigate, onOpen);
  const unshown = unshownPullRequestParts(place);
  return (
    <div
      className="flex min-h-0 flex-1 flex-col"
      data-testid="workspace-pull-request-place"
      // A two-finger swipe in a sidebar PR tab steps the sidebar's history, as ⌘← / ⌘→ do here.
      data-swipe-history="sidebar"
    >
      {unshown && (
        <div
          role="status"
          className="flex shrink-0 items-center gap-2 border-b border-border bg-muted/50 px-3 py-1.5 text-ui text-muted-foreground"
        >
          <span className="min-w-0 flex-1">{unshown}</span>
          <Button
            type="button"
            variant="ghost"
            size="sm"
            onClick={() => onNavigate(shownPullRequestPlace(place), { replace: true })}
          >
            Show what&apos;s here
          </Button>
        </div>
      )}
      {place.kind === "pulls" ? (
        <PullRequestPanel
          conversationId={conversationId}
          active={active}
          onOpenPullRequest={(url, section) => run(pullRequestChosen(url, section))}
        />
      ) : (
        <PullRequestPageBody
          key={place.url}
          conversationId={conversationId}
          prUrl={place.url}
          section={place.view}
          active={active}
          onSectionChange={(section) => run(pullRequestSectionChosen(place, section))}
          onShowAllPullRequests={() => run(allPullRequestsChosen())}
        />
      )}
    </div>
  );
}

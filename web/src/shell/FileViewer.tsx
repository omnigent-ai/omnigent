import { ProjectDocumentEditor } from "@/projectHome/ProjectDocumentEditor";
import {
  type ProjectDocumentSource,
  useProjectFileScope,
} from "@/projectHome/projectFileViewerScope";
import { SIGNED_OUT_DRAFT_OWNER } from "@/lib/workspaceDraftOwner";
import {
  readProjectFileDraft,
  updateProjectFileDraft,
  acknowledgeProjectFileDraft,
  acknowledgeProjectFileEditDraft,
  DELETED_PROJECT_FILE_COMMENT,
  subscribeProjectFileDraftAcknowledgement,
  getProjectFileDraftSubmission,
  submitProjectFileDraft,
  type ProjectFileDraft,
} from "@/projectHome/projectFileDrafts";
import { anchorStartIn } from "./commentAnchoring";
import {
  type CommentSelectionRequest,
  FINISH_COMMENT_FIRST,
  useCommentSelectionRequest,
} from "./commentSelectionHandoff";
// Right-panel file viewer with Shiki syntax highlighting and a comments side panel.
//
// Layout:
//   ┌─────────────────────────────────────────────────────┐
//   │ Header: [← close] · breadcrumb · [💬] · [Δ] · [⤓] │
//   ├──────────────────────────────────┬──────────────────┤
//   │  Code / diff viewer (scrollable) │  CommentsPanel   │
//   │  - Shiki highlighted             │  (toggleable)    │
//   │  - gutter icon → add comment    │                  │
//   └──────────────────────────────────┴──────────────────┘

import { DEFAULT_FILES_PANEL_PREFERENCES } from "@/lib/filesPanelPreferences";
import { SandboxResumeNoticeView } from "@/components/SandboxResumeNotice";
import { FileViewerContext, useWorkspacePaths, type FilePosition } from "./FileViewerContext";
import {
  revealInFileManager,
  revealLabel,
  useRevealTarget,
  useSessionHostId,
} from "./RevealInFileManager";
import { copyLinkWithToast } from "./copyLinkWithToast";
import { useOpenInActions } from "./OpenInMenu";
import {
  dismissFilePosition,
  isFilePositionDismissed,
  isFilePositionPending,
  stopFilePosition,
} from "./filePositionState";
import { toast } from "sonner";
import {
  lazy,
  Suspense,
  useCallback,
  useContext,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";
import {
  AlertTriangleIcon,
  ArrowLeftIcon,
  CheckIcon,
  ChevronDownIcon,
  ChevronLeftIcon,
  ChevronRightIcon,
  CodeIcon,
  Columns2Icon,
  DownloadIcon,
  ExternalLinkIcon,
  EyeIcon,
  EyeOffIcon,
  FileDiffIcon,
  FolderOpenIcon,
  LayoutGridIcon,
  Link2Icon,
  ListIcon,
  MessageSquareTextIcon,
  MoreHorizontalIcon,
  PencilLineIcon,
  RowsIcon,
  SearchIcon,
  Share2Icon,
  SquareArrowOutUpRightIcon,
  Trash2Icon,
  UploadIcon,
  UserPlusIcon,
  WrapTextIcon,
} from "lucide-react";
import { useSearchParams, useRebasePath } from "@/lib/routing";
import { Button } from "@/components/ui/button";
import { RenderErrorBoundary } from "@/components/RenderErrorBoundary";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSub,
  DropdownMenuSubContent,
  DropdownMenuSubTrigger,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu";
import {
  ALT_KEY,
  ARROW_LEFT_KEY,
  ARROW_RIGHT_KEY,
  CompactShortcutKeys,
  ESC_KEY,
  KeyboardShortcutTooltip,
  MOD_KEY,
} from "@/components/KeyboardShortcut";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { downloadApiFile, downloadWorkspaceFile, useFileContent } from "@/hooks/useFileContent";
import { useSandboxResume } from "@/hooks/useSandboxResume";
import { useHostSshTarget } from "@/hooks/useHostSshTarget";
import { useRepositoryContext } from "@/hooks/useRepositoryContext";
import { useSessionPullRequests } from "@/hooks/useSessionPullRequests";
import { followLinkWithPopupFallback } from "@/lib/openLinkInApp";
import { SessionActionMenuItem } from "@/components/SessionActionMenuItem";
import { workspaceFileLink } from "./fileCommands/codeHostFileLink";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { isFeatureEnabled } from "@/lib/capabilities";
import { workspaceSocketBridge } from "@/lib/nativeBridge";
import { isVideoFile } from "@/lib/video";
import type { ComparisonFileDiff } from "@/hooks/useComparisonFileDiff";
import { useFileDiff } from "@/hooks/useFileDiff";
import { useInertRef } from "@/hooks/useInertRef";
import {
  type Comment,
  useAddComment,
  useComments,
  useDeleteComment,
  useUpdateComment,
} from "@/hooks/useComments";
import { useAddressableComments } from "@/hooks/useAddressableComments";
import { CommentSenderProvider, useOptionalCommentSender } from "@/hooks/CommentSenderContext";
import { markCommentsSeen } from "@/hooks/useSeenComments";
import { useChatStore } from "@/store/chatStore";
import { useSessionFileMentions } from "@/hooks/useSessionFileMentions";
import { useResizablePanel } from "@/hooks/useResizablePanel";
import { useIOSNativeKeyboardInset } from "@/hooks/useIOSNativeKeyboardInset";
import { useWorkspaceChangedFiles } from "@/hooks/useWorkspaceChangedFiles";
import { PermissionsModal } from "@/components/PermissionsModal";
import { useSpacesEnabled } from "@/spaces/ui/spaceQueries";
import { useHtmlSpacePromotion } from "@/spaces/ui/useHtmlSpacePromotion";
import { cn } from "@/lib/utils";
import { SaveStatusChip } from "./SaveStatusChip";
import {
  WORKSPACE_SIDEBAR_LAYOUT,
  WORKSPACE_TOOLBAR_CLASS,
} from "./workspaceTabs/WorkspaceSidebarLayout";
import { copyText } from "@/lib/clipboard";
import { absoluteWorkspacePath } from "@/lib/composerContext";
import { isFileComment } from "@/lib/localReviewComments";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import {
  readFileViewPreferences,
  useFileViewPreference,
  writeFileViewPreference,
  writeFileViewPreferences,
} from "@/lib/fileViewPreferences";
import { isComponentFindActive } from "@/lib/findRouting";
import { hasCommandModifier } from "@/lib/hotkeys";
import { type ChangedSort, groupChangedFiles } from "./FlatFileList";
import { usePendingWork } from "@/hooks/usePendingWork";
import { pendingFileName } from "@/lib/pendingWork";
import { CodeViewer } from "./CodeViewer";
import {
  MONACO_SPLIT_BREAKPOINT,
  type SaveStatus,
  detectLang,
  hasNoTextDiff,
  hasPreviewSourceToggle,
  isBinaryPath,
  isImageFile,
  isMarkdownTooLargeForPreview,
  isMarkdownTooLargeForCommentablePreview,
  isMarkdownTooLargeForRichView,
  type PreviewableViewMode,
  resolveFileViewMode,
  isModelFile,
  isPdfFile,
  openHtmlArtifactInNewTab,
} from "./codeViewerHelpers";
import { CommentsPanel, hasPendingCommentEdit, type ActiveSelection } from "./CommentsPanel";
import { isDataTablePath, isSpreadsheetPath } from "./dataTable";
import { isVegaLitePath } from "@/components/charts/vegaLiteSpec";
import { useScrollRestore } from "./useScrollRestore";
import { decodePdfAnchor, isPdfAnchor, pdfAnchorMatchesPage } from "./pdfCommentHelpers";

// Load the editor on diff intent, in parallel with the file requests.
const loadMonacoDiffViewer = () => import("./MonacoDiffViewer");
const MonacoDiffViewer = lazy(() =>
  loadMonacoDiffViewer().then((m) => ({ default: m.MonacoDiffViewer })),
);

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

function isFormattedMarkdownAnchor(comment: Comment): boolean {
  return (
    !!comment.anchor_content &&
    detectLang(comment.path) === "markdown" &&
    comment.end_index - comment.start_index !== comment.anchor_content.length
  );
}

/**
 * Classify comments into open/addressed and remap open draft comments to
 * their correct absolute offsets when the file content has changed.
 *
 * - **open**: draft comment — kept with updated offsets if the anchor
 *   moved, or at stored offsets if the anchor is no longer present
 *   (never silently dropped).
 * - **addressed**: handled by the agent or user (status "addressed").
 *
 * Markdown formatting/entity spans use the source map to avoid unrelated literal copies.
 */
export function classifyAndRemapComments(
  comments: Comment[],
  fileContent: string,
  remapFormatted?: ((comment: Comment, content: string) => Comment) | null,
  remapAddressed = false,
): { open: Comment[]; addressed: Comment[] } {
  const open: Comment[] = [];
  const addressed: Comment[] = [];

  for (const c of comments) {
    const bucket = c.status === "addressed" ? addressed : open;
    if (c.status === "addressed" && !remapAddressed) {
      addressed.push(c);
      continue;
    }
    // Draft with no anchor — keep as-is.
    if (!c.anchor_content) {
      bucket.push(c);
      continue;
    }
    // PDF anchors store geometry in anchor_content; byte-offset remapping does
    // not apply to binary PDF content.
    if (isPdfAnchor(c.anchor_content)) {
      bucket.push(c);
      continue;
    }
    // File not yet loaded — keep at stored offsets rather than dropping.
    if (!fileContent) {
      bucket.push(c);
      continue;
    }
    // Keep raw spans while loading; a failed import (null) uses legacy search.
    if (isFormattedMarkdownAnchor(c) && remapFormatted !== null) {
      bucket.push(remapFormatted?.(c, fileContent) ?? c);
      continue;
    }
    // Search near the stored offset first to handle the common case of a
    // small edit before the anchor (insertion/deletion shifts the offset by
    // a few characters). Only fall back to a global search if not found
    // nearby, to avoid remapping to a different occurrence of the same text.
    const SEARCH_WINDOW = 200;
    const windowStart = Math.max(0, c.start_index - SEARCH_WINDOW);
    const windowEnd = Math.min(
      fileContent.length,
      c.start_index + c.anchor_content.length + SEARCH_WINDOW,
    );
    let nearbyIdx = -1;
    let nearbyDistance = Number.POSITIVE_INFINITY;
    let from = fileContent.indexOf(c.anchor_content, windowStart);
    while (from !== -1 && from <= windowEnd) {
      const distance = Math.abs(from - c.start_index);
      if (distance < nearbyDistance) {
        nearbyIdx = from;
        nearbyDistance = distance;
      }
      from = fileContent.indexOf(c.anchor_content, from + 1);
    }
    const idx = nearbyIdx !== -1 ? nearbyIdx : fileContent.indexOf(c.anchor_content);
    if (idx === -1) {
      // Anchor not found anywhere — keep at stored offsets rather than dropping.
      bucket.push(c);
      continue;
    }
    if (idx !== c.start_index) {
      // Text moved — update offsets.
      bucket.push({ ...c, start_index: idx, end_index: idx + c.anchor_content.length });
    } else {
      bucket.push(c);
    }
  }

  return { open, addressed };
}

export const PROJECT_COMMENT_LINK_MAX_PAGES = 10;
/** Floor (px) always reserved for the file-path label, so even a 1-char name
 * keeps a little breathing room before the toolbar collapses. */
const TOOLBAR_MIN_TITLE_PX = 48;
/** Ceiling (px) on the path reserve. A very long path is `truncate`d, so past
 * this we stop letting it push the toolbar into the overflow menu — otherwise a
 * deeply-nested filename would collapse the buttons even on a wide panel. */
const TOOLBAR_MAX_TITLE_PX = 280;

/**
 * Decide whether a header's inline toolbar buttons fit, or must collapse into a
 * single overflow ("⋯") menu.
 *
 * The decision is a function of ONE live variable — the header's available
 * width — compared against a width requirement assembled from
 * *state-independent* measurements:
 *
 *   collapsed  ⇔  headerWidth  <  backWidth + navWidth + titleReserve + chipWidth + buttonsWidth + gaps
 *
 * Each piece is measured from something whose value does NOT change when the
 * toggle flips, which is what keeps the comparison monotonic (collapse and
 * expand at the same threshold, never stuck):
 *   - `backRef`    → mobile close/back button (`shrink-0`, constant; 0 in
 *                    frameless desktop mode where it's absent).
 *   - `navRef`     → prev/next cluster (`shrink-0`, constant; 0 when absent).
 *   - `chipRef`    → save-status chip (`shrink-0`, constant; 0 when idle).
 *   - `measureRef` → OFFSCREEN clone of the full button row (never reflows).
 *   - `pathMeasureRef` → an OFFSCREEN, unconstrained clone of the path label.
 *                    Its `offsetWidth` is the label's intrinsic text width,
 *                    independent of the live layout. The reserve is that width
 *                    clamped to [MIN, MAX], so a longer filename collapses the
 *                    toolbar earlier than a short one (path-aware), while an
 *                    absurdly long path can't collapse it on a wide panel.
 *
 * NOTE: we must NOT measure the live `flex-1` path span — neither `offsetWidth`
 * (its rendered box grows to fill space freed by collapsing) nor `scrollWidth`
 * (which equals the box width once the box exceeds the text) is stable across
 * the toggle, so either would move the threshold and the toggle would get
 * stuck. The offscreen clone has no such coupling.
 */
function useToolbarOverflow(actionsKey: string): {
  headerRef: React.RefObject<HTMLDivElement | null>;
  backRef: React.RefObject<HTMLDivElement | null>;
  navRef: React.RefObject<HTMLDivElement | null>;
  pathMeasureRef: React.RefObject<HTMLSpanElement | null>;
  chipRef: React.RefObject<HTMLSpanElement | null>;
  trailingRef: React.RefObject<HTMLDivElement | null>;
  measureRef: React.RefObject<HTMLDivElement | null>;
  collapsed: boolean;
} {
  const headerRef = useRef<HTMLDivElement | null>(null);
  const backRef = useRef<HTMLDivElement | null>(null);
  const navRef = useRef<HTMLDivElement | null>(null);
  const pathMeasureRef = useRef<HTMLSpanElement | null>(null);
  const chipRef = useRef<HTMLSpanElement | null>(null);
  const trailingRef = useRef<HTMLDivElement | null>(null);
  const measureRef = useRef<HTMLDivElement | null>(null);
  const [collapsed, setCollapsed] = useState(false);

  useLayoutEffect(() => {
    const header = headerRef.current;
    const measure = measureRef.current;
    if (!header || !measure || typeof ResizeObserver === "undefined") return;
    const evaluate = () => {
      const style = getComputedStyle(header);
      const padX = parseFloat(style.paddingLeft) + parseFloat(style.paddingRight);
      const available = header.clientWidth - padX;
      if (available <= 0) return; // not laid out yet (or jsdom) — keep current state.

      const backWidth = backRef.current?.offsetWidth ?? 0;
      const navWidth = navRef.current?.offsetWidth ?? 0;
      const chipWidth = chipRef.current?.offsetWidth ?? 0;
      const trailingWidth = trailingRef.current?.offsetWidth ?? 0;
      const buttonsWidth = measure.scrollWidth;
      // Path-aware reserve: the label's intrinsic text width, clamped. Measured
      // from an OFFSCREEN, unconstrained clone of the label — NOT the live
      // `flex-1` span, whose scrollWidth would equal its (variable) box width
      // once the box grows wider than the text, breaking monotonicity.
      const pathNatural = pathMeasureRef.current?.offsetWidth ?? 0;
      const titleReserve = Math.min(
        Math.max(pathNatural, TOOLBAR_MIN_TITLE_PX),
        TOOLBAR_MAX_TITLE_PX,
      );
      // ~12px covers the inter-group flex gaps.
      const required =
        backWidth + navWidth + titleReserve + chipWidth + buttonsWidth + trailingWidth + 12;
      setCollapsed(available < required);
    };
    evaluate();
    // Observe only the header (the sole live variable). Content changes (action
    // set / chip / nav / path per file) are picked up by the effect re-running
    // on `actionsKey`, which calls evaluate() once.
    const ro = new ResizeObserver(evaluate);
    ro.observe(header);
    return () => ro.disconnect();
  }, [actionsKey]);

  return {
    headerRef,
    backRef,
    navRef,
    pathMeasureRef,
    chipRef,
    trailingRef,
    measureRef,
    collapsed,
  };
}

// ---------------------------------------------------------------------------
// FileViewer
// ---------------------------------------------------------------------------

/** The Unsaved changes dialog's pending choice; `answersHost` marks a host's leave question. */
interface PendingLeave {
  apply: () => void;
  cancel?: () => void;
  answersHost?: boolean;
}

interface FileViewerProps {
  onDirtyChange?: (dirty: boolean) => void;
  onManageProjectFile?: () => void;
  projectFallback?: ReactNode;
  title?: string;
  labelledActions?: boolean;
  fileLink?: string;
  onOpenInNewTab?: () => void;
  syncUrl?: boolean;
  /** A comment whose thread opens with the file, as a `?comment=` link asks for. */
  linkedCommentId?: string;
  /** A selection handed from another view, to start a comment on once the file loads. */
  commentSelection?: CommentSelectionRequest;
  agentId?: string | null;
  position?: FilePosition;
  open: boolean;
  /** Media visibility is independent of the mounted editor and its navigation guard. */
  mediaActive?: boolean;
  conversationId: string;
  path: string;
  onClose: () => void;

  /** Called when the user navigates to a different file via the prev/next buttons. */
  onNavigateTo?: (path: string) => void;
  /** Opens session sharing with a fullscreen link to this file. */
  onShare?: () => void;
  shareDisabledReason?: string;
  /**
   * Numeric permission level for the current user on this session
   * (1 = read, 2 = edit, 3 = manage, 4 = owner). ``null`` means
   * single-user mode (no restrictions enforced).
   */
  permissionLevel?: number | null;
  /**
   * The file's diff under the session's chosen comparison, for a viewer that shows what the
   * Changes review shows. Without it, the diff is against the last commit, as it always was.
   */
  comparisonDiff?: ComparisonFileDiff;
  /**
   * Frameless mode: renders as a flex-1 div filling the parent instead
   * of a push-panel aside with its own width and slide animation. Used
   * when the viewer is embedded inside the inline right panel.
   */
  frameless?: boolean;
  /** Shown in place of the header's path, such as the tabs sidebar's breadcrumbs. */
  pathHeader?: ReactNode;
  /**
   * Inside a ``WorkspaceSidebarLayout`` page: the toolbar spans the page and the content
   * sits beside the sidebar. Needs ``frameless``.
   */
  besideSidebar?: boolean;
  /** Shown first in the toolbar, such as a sidebar's toggle. */
  toolbarLeading?: ReactNode;
  /** Shown last in the toolbar, such as the toggle of a sidebar docked below it at the right. */
  toolbarTrailing?: ReactNode;
  /**
   * Shows the file's changes in the Changes review, as the tabs sidebar's text files do:
   * the toolbar's diff button then reads "Show changes", and "Open file" in a diff.
   */
  onShowChanges?: () => void;
  /** The same frameless viewer fills the mobile viewport without remounting. */
  mobileOverlay?: boolean;
  /** Only the active viewport mounts the diff editor and synchronizes the URL. */
  viewport?: "desktop" | "mobile";
  /** Called after confirming unsaved edits when closing the active file tab. */
  onCloseTab?: () => void;
  /**
   * Registers the question a host asks before it leaves this file, while the editor has
   * unsaved edits. It asks this viewer's own Unsaved changes dialog; returns the unregister.
   */
  registerLeaveGuard?: (guard: () => Promise<"leave" | "cancel">) => () => void;
  /** Set while the viewer fills the workspace full screen; Escape then exits full screen. */
  onExitFullScreen?: () => void;
  /** Called when the comments panel opens or closes inside the viewer. */
  onCommentsOpenChange?: (open: boolean) => void;
  /**
   * Sort order for the prev/next navigation. Must match the order the
   * Changes list (`FilesPanel` → `FlatFileList`) is sorted by, or the
   * "X/N" index won't line up with the list. Defaults to the panel's default sort.
   */
  sort?: ChangedSort;
}

/** The selection, tied to the open comment whose range it matches exactly, if any. */
function withMatchingComment(
  selection: ActiveSelection,
  comments: readonly Comment[],
): ActiveSelection {
  if (selection.comment_id != null) return selection;
  const comment = comments.find(
    (c) => c.start_index === selection.start_index && c.end_index === selection.end_index,
  );
  return comment ? { ...selection, comment_id: comment.id } : selection;
}

/** The preview can't show comment anchors, so a linked or picked comment opens Source. */
function previewHidesComments(path: string): boolean {
  return isDataTablePath(path) || isVegaLitePath(path);
}

/**
 * Outer wrapper that resolves the agentId and provides a
 * `CommentSenderContext`. The body lives in `FileViewerBody`, which
 * reads the (possibly `null`) sender via `useOptionalCommentSender`.
 *
 * This keeps the "no agent registered" fallback inside the provider.
 */
export function FileViewer(props: FileViewerProps) {
  // boundAgentId is populated from the active session's agent binding —
  // works for both template agents and session-scoped agents from
  // `omnigent run --server`.
  const agentId = useChatStore((s) => s.boundAgentId);
  return (
    <CommentSenderProvider
      sessionId={props.conversationId}
      agentId={props.agentId === undefined ? agentId : props.agentId}
    >
      <FileViewerBody {...props} />
    </CommentSenderProvider>
  );
}

/** Beside a sidebar, the banner and content share the grid cell next to it; elsewhere, no wrapper. */
function BesideSidebarContent({ beside, children }: { beside: boolean; children: ReactNode }) {
  if (!beside) return children;
  return (
    <div className={cn("flex min-h-0 flex-1 flex-col", WORKSPACE_SIDEBAR_LAYOUT.content)}>
      {children}
    </div>
  );
}

function FileViewerBody({
  onDirtyChange,
  onManageProjectFile,
  title,
  labelledActions = false,
  fileLink,
  onOpenInNewTab,
  projectFallback,
  syncUrl = true,
  linkedCommentId,
  commentSelection,
  position,
  open,
  mediaActive = true,
  conversationId,
  path,
  onClose,
  onCloseTab,
  registerLeaveGuard,
  onExitFullScreen,
  onNavigateTo,
  onShare,
  shareDisabledReason,
  permissionLevel,
  comparisonDiff,
  frameless,
  pathHeader,
  besideSidebar = false,
  toolbarLeading,
  toolbarTrailing,
  onShowChanges,
  mobileOverlay = false,
  viewport,
  onCommentsOpenChange,
  sort = DEFAULT_FILES_PANEL_PREFERENCES.sort,
}: FileViewerProps) {
  // null = single-user mode (no enforcement); undefined = prop not provided (treat as unrestricted).
  // LEVEL_EDIT = 2; levels below 2 are read-only.
  const project = useProjectFileScope(conversationId);
  const projectDocument = project !== null;
  const permissionCanEdit = project
    ? project.level >= 2
    : permissionLevel == null || permissionLevel >= 2;
  // Same gate as the composer's "@"-mention menu, so "Attach to agent" only
  // shows when the session's agent will open the attached path.
  const sessionHarness = useChatStore((s) => s.sessionHarness);
  const sessionHostId = useSessionHostId(conversationId);
  const attachToAgent = useSessionFileMentions(
    conversationId,
    sessionHarness,
    sessionHostId,
    !project,
  );
  const [searchParams, setSearchParams] = useSearchParams();
  const rebasePath = useRebasePath();
  const isMobile = useIsMobileViewport();
  const { root: workspaceRoot } = useWorkspacePaths();
  const isActiveViewport = viewport === undefined || (viewport === "mobile") === isMobile;
  // Capture URL params once on open — we don't want re-renders caused by our own
  // param writes to re-run the initialization logic.
  const initialDiffRef = useRef(syncUrl && searchParams.get("diff") === "1");
  const linkedFileRef = useRef(initialDiffRef.current ? { conversationId, path } : null);
  // A stale ?comment= in the address bar doesn't take over a selection handed here.
  const initialCommentIdRef = useRef(
    linkedCommentId ?? (syncUrl && !commentSelection ? searchParams.get("comment") : null),
  );
  // Seeded from the parent's persisted state on remount (e.g. returning to a
  // tab); defaults closed on a fresh open. The linked-comment / fresh-open
  // effects below only force it open, never closed, so a restored-open value
  // survives and a restored-closed value can still be opened by ?comment=.
  const [commentsOpen, setCommentsOpen] = useState(!!project);
  // In frameless mode the panel is embedded in the parent aside — no own
  // width or slide animation. Still call the hook unconditionally to
  // satisfy Rules of Hooks; just pass false so it never animates.
  // When the comments panel is open it takes up w-60 (240px), so require
  // enough width for both the code viewer (320px) and the comments panel.
  const COMMENTS_PANEL_WIDTH_PX = 240; // Tailwind w-60
  const minWidthPx = commentsOpen ? 480 + COMMENTS_PANEL_WIDTH_PX : undefined;
  const { panelWidth, handleProps, isDesktop } = useResizablePanel(
    frameless ? false : open,
    50,
    frameless ? undefined : minWidthPx,
  );
  // The mobile viewer is a `fixed inset-0` overlay, so the iOS shell-lock
  // (useIOSViewportLock) — which only resizes flow content inside .app-shell —
  // doesn't lift it above the soft keyboard. Pad the overlay's bottom by the
  // keyboard inset so the comments panel and its (auto-focused) textarea stay
  // visible. No-op off iOS / with the keyboard closed or in the desktop rail.
  const keyboardInset = useIOSNativeKeyboardInset((!frameless || mobileOverlay) && open);
  const onScreen = open && isActiveViewport && mediaActive;
  const changedFiles = useWorkspaceChangedFiles(conversationId);
  // A chosen comparison's listing says which files changed; otherwise the last commit's does.
  const comparisonListing = comparisonDiff?.base === "comparison" ? comparisonDiff : null;
  // Whether the file is gone from the workspace, so there's nothing to read or open. A
  // comparison ending at a commit can delete a file that's still here, so only one ending at
  // the working copy answers that; otherwise the last commit's listing does.
  const isDeletedFile =
    comparisonListing?.headIsWorkingCopy === true
      ? comparisonListing.deleted
      : (changedFiles.data?.data.some((f) => f.path === path && f.status === "deleted") ?? false);
  const serverInfo = useServerInfo();
  // The host's SSH alias lets the desktop read a host on another machine directly.
  const directReads =
    workspaceSocketBridge() !== null && isFeatureEnabled(serverInfo, "workspace_direct_access");
  const sshTarget = useHostSshTarget(directReads ? sessionHostId : null, conversationId);
  // Video playback reads the complete binary on demand, never the capped JSON preview.
  const fileQuery = useFileContent(
    conversationId,
    (!project && isVideoFile(path)) || isDeletedFile || projectFallback ? null : path,
    {
      visible: onScreen,
      ...(sshTarget ? { sshTarget } : {}),
    },
  );
  const sandboxResume = useSandboxResume(project ? null : conversationId);

  // Build the navigable file list from all changed files (including deleted),
  // sorted the same way FilesPanel sorts its flat view so the "X/N" index
  // matches the Changes list position. Memoized so the sort runs only when the
  // changed-files list or sort order changes, not on every viewer re-render.
  const navigableFiles = useMemo(
    () =>
      groupChangedFiles(changedFiles.data?.data ?? [], sort).flatMap((group) =>
        group.files.map((file) => file.path),
      ),
    [changedFiles.data?.data, sort],
  );
  const currentNavIdx = navigableFiles.indexOf(path);
  const prevPath = currentNavIdx > 0 ? navigableFiles[currentNavIdx - 1] : null;
  const nextPath =
    currentNavIdx >= 0 && currentNavIdx < navigableFiles.length - 1
      ? navigableFiles[currentNavIdx + 1]
      : null;
  const commentsQuery = useComments(conversationId, path);
  const projectPaging = commentsQuery.projectPaging;
  const addComment = useAddComment(conversationId);
  const updateComment = useUpdateComment(conversationId);
  const deleteComment = useDeleteComment(conversationId);
  const [projectCommentError, setProjectCommentError] = useState<Error | null>(null);
  useEffect(() => setProjectCommentError(null), [conversationId, path]);
  const writeProjectComment = async (write: () => Promise<unknown>): Promise<boolean> => {
    setProjectCommentError(null);
    try {
      await write();
      return true;
    } catch (error) {
      setProjectCommentError(error instanceof Error ? error : new Error(String(error)));
      return false;
    }
  };
  const rereadProjectFile = project?.onReadDenied;
  const readRecoveryPending = project?.readRecoveryPending ?? false;
  useEffect(() => {
    if (
      !readRecoveryPending &&
      [fileQuery.error, commentsQuery.error].some(
        (error) => error && "status" in error && [401, 403, 404].includes(Number(error.status)),
      )
    )
      rereadProjectFile?.(Math.max(fileQuery.errorUpdatedAt, commentsQuery.errorUpdatedAt));
  }, [
    rereadProjectFile,
    readRecoveryPending,
    fileQuery.error,
    commentsQuery.error,
    fileQuery.errorUpdatedAt,
    commentsQuery.errorUpdatedAt,
  ]);
  const commentsInitializedRef = useRef(false);
  const linkedCommentAppliedRef = useRef(false);
  const [linkedCommentStatus, setLinkedCommentStatus] = useState<string | null>(null);
  useEffect(() => {
    if (!projectDocument) return;
    initialCommentIdRef.current = linkedCommentId ?? null;
    linkedCommentAppliedRef.current = false;
    setLinkedCommentStatus(null);
  }, [projectDocument, linkedCommentId, project?.commentActivation]);
  const viewModeInitializedRef = useRef(false);
  const prevOpenRef = useRef(open);
  const [savedDraft, setSavedDraft] = useState(() =>
    project ? readProjectFileDraft(project.projectId, project.file.id, project.owner) : null,
  );
  const [, refreshDraftSubmission] = useState(0);
  const draftSubmission = project
    ? getProjectFileDraftSubmission(
        project.projectId,
        project.file.id,
        project.owner,
        savedDraft?.revision,
      )
    : undefined;
  useEffect(() => {
    if (!draftSubmission) return;
    let mounted = true;
    const settled = () => {
      if (mounted) refreshDraftSubmission((version) => version + 1);
    };
    void draftSubmission.then(settled, settled);
    return () => {
      mounted = false;
    };
  }, [draftSubmission]);
  const saveDraft = useCallback(
    (
      patch: Partial<ProjectFileDraft> | ((current: ProjectFileDraft) => Partial<ProjectFileDraft>),
    ) => {
      if (!project) return;
      const next = updateProjectFileDraft(
        project.projectId,
        project.file.id,
        patch,
        project.owner,
        savedDraftRef.current,
      );
      savedDraftRef.current = next;
      setSavedDraft(next);
      return next;
    },
    [project],
  );
  const [activeSelection, setActiveSelection] = useState<ActiveSelection | null>(
    savedDraft?.selection ?? null,
  );
  const restoredDraftSelection = useRef(savedDraft?.selection);
  const [viewedSelection, setViewedSelection] = useState<ActiveSelection | null>(null);
  // Measured width of the code/diff content area. Drives whether the
  // split/unified toggle is offered: split is only usable at >= the Monaco
  // breakpoint, so below it we hide the toggle to avoid a no-op control.
  // null = not yet measured (or zero, e.g. jsdom) — treat as "wide enough" so
  // the toggle shows by default and only hides once a real narrow width lands.
  const contentAreaRef = useRef<HTMLDivElement | null>(null);
  // The viewer's outer element, used to scope Cmd+F to when focus is inside the
  // file viewer (vs the chat/composer, which owns find-in-page). Callback ref so
  // one handle serves both the framed <aside> and the frameless <div> root.
  const viewerRootRef = useRef<HTMLElement | null>(null);
  const setViewerRoot = useCallback((el: HTMLElement | null) => {
    viewerRootRef.current = el;
  }, []);
  const setFramedViewerRoot = useInertRef<HTMLElement>(!open, setViewerRoot);
  const [contentWidth, setContentWidth] = useState<number | null>(null);
  // Tracks the in-progress comment textarea body. Used by MarkdownCommentPlugin
  // to decide whether to preserve the pending mark when the user clicks away.
  const pendingBodyRef = useRef(savedDraft?.body ?? "");
  const savedDraftRef = useRef(savedDraft);
  savedDraftRef.current = savedDraft;
  useEffect(() => {
    if (!project) return;
    return subscribeProjectFileDraftAcknowledgement(
      project.projectId,
      project.file.id,
      project.owner,
      (revision, next, commentId) => {
        if (commentId) {
          if (
            revision !== DELETED_PROJECT_FILE_COMMENT &&
            savedDraftRef.current?.editRevisions?.[commentId] !== revision
          )
            return false;
          const { [commentId]: _edit, ...edits } = savedDraftRef.current?.edits ?? {};
          const { [commentId]: _revision, ...editRevisions } =
            savedDraftRef.current?.editRevisions ?? {};
          const acknowledged = {
            body: "",
            selection: null,
            ...savedDraftRef.current,
            edits,
            editRevisions,
          };
          savedDraftRef.current = acknowledged;
          setSavedDraft(acknowledged);
          return true;
        }
        if (savedDraftRef.current?.revision !== revision) return false;
        const acknowledged =
          project.owner === SIGNED_OUT_DRAFT_OWNER
            ? {
                ...next,
                edits: savedDraftRef.current?.edits ?? {},
                editRevisions: savedDraftRef.current?.editRevisions,
              }
            : next;
        pendingBodyRef.current = "";
        savedDraftRef.current = acknowledged;
        setSavedDraft(acknowledged);
        setActiveSelection(null);
        return true;
      },
    );
  }, [project]);
  const selectionRef = useRef(activeSelection);
  selectionRef.current = activeSelection;
  const pendingCommentEdits = useRef(new Set<string>());
  // Only a successful final page can rule out an edit's comment. Keep its draft either way.
  const completeComments =
    commentsQuery.isSuccess &&
    commentsQuery.fetchStatus === "idle" &&
    projectPaging?.hasMore === false
      ? commentsQuery.data
      : undefined;
  useLayoutEffect(() => {
    const reader = project?.pendingComment;
    if (!reader) return;
    const fileId = project?.file.id;
    reader.current = (targetFileId) => {
      if (
        pendingCommentEdits.current.size ||
        (targetFileId !== fileId && pendingBodyRef.current.trim())
      )
        return true;
      const edits = savedDraftRef.current?.edits;
      if (!edits) return false;
      return completeComments
        ? completeComments.some(({ id, body }) => hasPendingCommentEdit(edits[id], body))
        : Object.values(edits).some((body) => body.trim());
    };
    return () => {
      reader.current = null;
    };
  }, [project?.pendingComment, project?.file.id, completeComments]);
  const [projectEdit, setProjectEdit] = useState<ProjectDocumentSource | null>(null);
  const [isEditorDirty, setIsEditorDirty] = useState(false);
  // Acceptance clears this synchronously before entering another navigation guard.
  const isEditorDirtyRef = useRef(false);
  const handleDirtyChange = useCallback(
    (dirty: boolean) => {
      isEditorDirtyRef.current = dirty;
      setIsEditorDirty(dirty);
      onDirtyChange?.(dirty);
    },
    [onDirtyChange],
  );
  // Auto-save lifecycle reported up from the Monaco editor, shown as a status
  // chip in the toolbar (the editor itself no longer has a Save button).
  const [saveStatus, setSaveStatus] = useState<SaveStatus>("idle");
  const [projectDownloadError, setProjectDownloadError] = useState<Error | null>(null);
  useEffect(() => {
    if (project?.readRecoveryRevision) setProjectDownloadError(null);
  }, [project?.readRecoveryRevision]);
  const projectReadError = project
    ? (project.readRefusalError ??
      [fileQuery.error, commentsQuery.error, projectDownloadError].find(
        (error) => error && "status" in error && [401, 403].includes(Number(error.status)),
      ))
    : undefined;
  const projectReadDenied = !!projectReadError;
  const canEdit = permissionCanEdit && !projectReadDenied;
  const reportReadRefusal = project?.onReadRefusal;
  useEffect(() => {
    reportReadRefusal?.(projectReadDenied);
  }, [reportReadRefusal, projectReadDenied]);
  const [pendingAction, setPendingAction] = useState<PendingLeave | null>(null);
  // Mirrors the dialog's action, so a newer request can answer the one it replaces.
  const pendingActionRef = useRef<PendingLeave | null>(null);
  const showPendingAction = useCallback((next: PendingLeave | null) => {
    pendingActionRef.current = next;
    setPendingAction(next);
  }, []);
  // TOC panel state (for markdown preview)
  const [tocOpen, setTocOpen] = useState(false);
  // Reset selection state whenever the file changes.
  useEffect(() => {
    if (!projectDocument) {
      setActiveSelection(null);
      handleDirtyChange(false);
    }
    setViewedSelection(null);
    setSaveStatus("idle");
    setTocOpen(false);
  }, [path, handleDirtyChange, projectDocument]);
  // Reset comments initialization when the viewer transitions from closed to open,
  // so the panel state is derived from the freshly-opened file's comments.
  // When navigating via < > arrows (path changes while already open), the
  // initialized flag remains set, preserving whatever panel state the user set.
  useEffect(() => {
    if (open && !prevOpenRef.current) {
      commentsInitializedRef.current = false;
    }
    prevOpenRef.current = open;
  }, [open]);
  // Mark the panel as initialized once comment data arrives so re-navigating
  // between files doesn't reset the user's manual open/close choice.
  useEffect(() => {
    if (!open || commentsInitializedRef.current) return;
    if (commentsQuery.data === undefined) return;
    commentsInitializedRef.current = true;
  }, [open, commentsQuery.data]);
  // Comments count as seen only while the comments panel is OPEN on
  // this file — merely opening the file (markers in the gutter, panel
  // collapsed) must NOT clear them from the Inbox page / sidebar badge
  // (`useCommentInbox`). The panel opens via the toggle button, a
  // gutter-marker click / text selection, or an inbox "Open file"
  // deep link (?comment= auto-opens it) — all moments the comment
  // bodies are actually on screen. Re-runs whenever the comment list
  // refreshes, so a comment arriving while the panel is open is
  // marked seen too.
  useEffect(() => {
    if (!open || !commentsOpen || commentsQuery.data === undefined) return;
    markCommentsSeen(commentsQuery.data.filter(isFileComment).map((c) => c.id));
  }, [open, commentsOpen, commentsQuery.data]);
  // Notify parent when comments panel opens or closes (e.g. so the parent
  // can widen the inline panel to fit both the code viewer and comments).
  useEffect(() => {
    onCommentsOpenChange?.(commentsOpen);
  }, [commentsOpen, onCommentsOpenChange]);
  // Reloading or closing the page asks first while there are unsaved changes.
  usePendingWork(isEditorDirty ? { kind: "file", name: pendingFileName(path) } : null);

  const guardDirty = useCallback(
    (action: () => void, cancel?: () => void, answersHost = false) => {
      if (isEditorDirtyRef.current) {
        const replaced = pendingActionRef.current;
        showPendingAction({ apply: action, cancel, answersHost });
        // A host still waiting on the dialog hears "cancel": a newer request took its place.
        if (replaced?.answersHost) replaced.cancel?.();
        return;
      }
      action();
    },
    [showPendingAction],
  );

  // A host leaving the file, such as a tab closing, asks the same question first.
  useEffect(() => {
    if (!isEditorDirty || !registerLeaveGuard) return undefined;
    const waiting = new Set<(answer: "leave" | "cancel") => void>();
    const unregister = registerLeaveGuard(
      () =>
        new Promise((resolve) => {
          const answer = (choice: "leave" | "cancel") => {
            waiting.delete(answer);
            resolve(choice);
          };
          waiting.add(answer);
          guardDirty(
            () => answer("leave"),
            () => answer("cancel"),
            true,
          );
        }),
    );
    return () => {
      unregister();
      // Unmounting, or the edits going away, answers a question still open.
      if (waiting.size > 0 && pendingActionRef.current?.answersHost) showPendingAction(null);
      for (const answer of [...waiting]) answer("cancel");
    };
  }, [isEditorDirty, registerLeaveGuard, guardDirty, showPendingAction]);

  const downloadFile = useCallback(() => {
    if (project) setProjectDownloadError(null);
    (project
      ? downloadApiFile(project.file.url, project.file.filename)
      : downloadWorkspaceFile(conversationId, path)
    ).catch((error: unknown) => {
      if (project && error instanceof Error) {
        setProjectDownloadError(error);
        if ("status" in error && [401, 403, 404].includes(Number(error.status)))
          project.onReadDenied();
      } else toast.error("Download failed");
    });
  }, [conversationId, path, project]);

  // Pop the HTML artifact into its own browser tab. The artifact is rendered in
  // a sandboxed, opaque-origin iframe (see `openHtmlArtifactInNewTab`), so it
  // stays isolated from the host app — full-window rendering, no origin sharing.
  const openHtmlInNewTab = useCallback(() => {
    const data = fileQuery.data;
    if (!data) return;
    const opened = openHtmlArtifactInNewTab(data.content, path.split("/").pop() ?? path);
    if (!opened) {
      // window.open returned null — almost always a popup blocker. There's no
      // toast surface here, so log it rather than failing silently.
      console.warn("Open in new tab: the browser blocked the popup window.");
    }
  }, [fileQuery.data, path]);

  const copyFileLink = useCallback(() => {
    const url = new URL(fileLink ?? window.location.href);
    if (!syncUrl && !fileLink) {
      url.pathname = rebasePath(`/c/${conversationId}`);
      url.search = "";
      url.searchParams.set("file", path);
    }
    if (!activeSelection) url.searchParams.delete("comment");
    copyLinkWithToast(url.toString());
  }, [activeSelection, syncUrl, rebasePath, conversationId, path, fileLink]);

  const copyCommentLink = useCallback(
    (commentId: string) => {
      if (typeof navigator === "undefined" || !navigator.clipboard?.writeText) return;
      const url = new URL(fileLink ?? window.location.href);
      if (!syncUrl && !fileLink) {
        url.pathname = rebasePath(`/c/${conversationId}`);
        url.search = "";
        url.searchParams.set("file", path);
      }
      url.searchParams.set("comment", commentId);
      navigator.clipboard
        .writeText(url.toString())
        .then(undefined, (err) => console.warn("Failed to copy comment link", err));
    },
    [syncUrl, rebasePath, conversationId, path, fileLink],
  );

  const sender = useOptionalCommentSender();

  const allComments = useMemo(
    () => (commentsQuery.data ?? []).filter(isFileComment),
    [commentsQuery.data],
  );
  const fileContent = useMemo(() => fileQuery.data?.content ?? "", [fileQuery.data]);
  const [remapFormatted, setRemapFormatted] = useState<
    ((comment: Comment, content: string) => Comment) | null
  >();
  const needsMarkdownRemap = allComments.some(
    (comment) =>
      (comment.status !== "addressed" || projectDocument) && isFormattedMarkdownAnchor(comment),
  );
  useEffect(() => {
    if (!needsMarkdownRemap || remapFormatted !== undefined) return;
    let cancelled = false;
    import("./markdownCommentRemap").then(
      ({ remapFormattedMarkdownComment }) => {
        if (!cancelled) setRemapFormatted(() => remapFormattedMarkdownComment);
      },
      (error) => {
        if (cancelled) return;
        console.warn("Unable to load Markdown comment remapping; using legacy search", error);
        setRemapFormatted(null);
      },
    );
    return () => {
      cancelled = true;
    };
  }, [needsMarkdownRemap, remapFormatted]);
  const [projectAnchorMatch, setProjectAnchorMatch] = useState<{
    content: string;
    match: (comment: Comment) => boolean;
    originalRangeMatches: (comment: Comment) => boolean;
    remap: (comment: Comment) => Comment | null;
  } | null>(null);
  useEffect(() => {
    if (!projectDocument || detectLang(path) !== "markdown" || !fileQuery.data) return;
    let cancelled = false;
    const sourceAnchor = (comment: Comment): Comment | null => {
      if (!comment.anchor_content || isFormattedMarkdownAnchor(comment)) return null;
      const start = anchorStartIn(fileContent, comment.anchor_content, comment.start_index);
      return start < 0
        ? null
        : {
            ...comment,
            start_index: start,
            end_index: start + comment.anchor_content.length,
          };
    };
    void Promise.all([
      import("@tiptap/core"),
      import("@tiptap/markdown"),
      import("./markdownDocumentExtensions"),
      import("./TipTapEditorHelpers"),
      import("./tiptapMarkdownPatches"),
    ])
      .then(([core, markdown, extensions, helpers, patches]) => {
        patches.installMarkdownParserPatch();
        const configured = extensions.createMarkdownDocumentExtensions("", "");
        const manager = new markdown.MarkdownManager({ extensions: configured });
        const doc = core.getSchema(configured).nodeFromJSON(manager.parse(fileContent));
        const remap = (comment: Comment) =>
          sourceAnchor(comment) ??
          (helpers.findPmRangeForComment(doc, comment, fileContent, manager)
            ? helpers.remapMarkdownComment(doc, comment, fileContent, manager)
            : null);
        if (!cancelled)
          setProjectAnchorMatch({
            content: fileContent,
            match: (comment) =>
              helpers.findPmRangeForComment(doc, comment, fileContent, manager) !== null ||
              sourceAnchor(comment) !== null,
            remap,
            originalRangeMatches: (comment) => {
              const moved = remap(comment);
              return (
                moved?.start_index === comment.start_index && moved.end_index === comment.end_index
              );
            },
          });
      })
      .catch(() => {
        if (!cancelled)
          setProjectAnchorMatch({
            content: fileContent,
            match: (comment) => sourceAnchor(comment) !== null,
            originalRangeMatches: (comment) =>
              fileContent.slice(comment.start_index, comment.end_index) === comment.anchor_content,
            remap: sourceAnchor,
          });
      });
    return () => {
      cancelled = true;
    };
  }, [projectDocument, path, fileQuery.data, fileContent]);
  const markdownAnchorPending =
    !!project && detectLang(path) === "markdown" && projectAnchorMatch?.content !== fileContent;
  // Confirm cached byte changes before retiring geometry; a refetch alone is not a change.
  const pdfBlob =
    project && fileQuery.data?.content_type === "application/pdf" ? fileQuery.data.blob : undefined;
  const [pdfTextPages, setPdfTextPages] = useState({
    blob: pdfBlob,
    pages: new Map<number, HTMLElement>(),
  });
  const handlePdfTextLayerReady = useCallback(
    (page: number, element: HTMLElement) => {
      setPdfTextPages((current) => ({
        blob: pdfBlob,
        pages: new Map(current.blob === pdfBlob ? current.pages : []).set(page, element),
      }));
      const restored = restoredDraftSelection.current;
      if (restored && restored === selectionRef.current) {
        const anchor = decodePdfAnchor(restored.anchor_content);
        if (anchor?.page === page && !pdfAnchorMatchesPage(anchor, element)) {
          setActiveSelection(null);
          saveDraft({ selection: null });
        }
      }
    },
    [pdfBlob, saveDraft],
  );
  const [pdfAnchorVersion, setPdfAnchorVersion] = useState<{
    blob: Blob;
    bytes: Uint8Array;
    generation: number;
    currentIds: Set<string>;
    selection: ActiveSelection | null;
  } | null>(null);
  const firstPdfBlobRef = useRef(pdfBlob);
  if (!firstPdfBlobRef.current && pdfBlob) firstPdfBlobRef.current = pdfBlob;
  const pdfAnchorVersionRef = useRef(pdfAnchorVersion);
  pdfAnchorVersionRef.current = pdfAnchorVersion;
  const pdfSelectionRef = useRef(activeSelection);
  pdfSelectionRef.current = activeSelection;
  useEffect(() => {
    if (!pdfBlob) return;
    let cancelled = false;
    const previous = pdfAnchorVersionRef.current;
    const captured = pdfSelectionRef.current;
    const currentBytes = pdfBlob.arrayBuffer().then((buffer) => new Uint8Array(buffer));
    const baselineBytes = previous
      ? Promise.resolve(previous.bytes)
      : firstPdfBlobRef.current === pdfBlob
        ? currentBytes
        : firstPdfBlobRef.current!.arrayBuffer().then((buffer) => new Uint8Array(buffer));
    void Promise.all([currentBytes, baselineBytes]).then(([bytes, baseline]) => {
      if (cancelled) return;
      const changed =
        baseline.length !== bytes.length || bytes.some((byte, index) => byte !== baseline[index]);
      setPdfAnchorVersion((current) => ({
        blob: pdfBlob,
        bytes,
        generation: (previous?.generation ?? 0) + (changed ? 1 : 0),
        currentIds: changed ? new Set() : (current?.currentIds ?? new Set()),
        selection: changed ? captured : (current?.selection ?? null),
      }));
    });
    return () => {
      cancelled = true;
    };
  }, [pdfBlob]);
  const pdfAnchorPending = !!pdfBlob && pdfAnchorVersion?.blob !== pdfBlob;
  const stalePdfSelection = pdfAnchorVersion?.selection;
  const unanchoredIds = useMemo(
    () =>
      new Set(
        project && fileQuery.data
          ? allComments
              .filter((comment) => {
                if (!comment.anchor_content)
                  return comment.start_index !== 0 || comment.end_index !== 0;
                if (isPdfAnchor(comment.anchor_content)) {
                  const anchor = decodePdfAnchor(comment.anchor_content);
                  const page =
                    pdfTextPages.blob === pdfBlob
                      ? pdfTextPages.pages.get(anchor?.page ?? 0)
                      : undefined;
                  return (
                    fileQuery.data.content_type !== "application/pdf" ||
                    !anchor ||
                    !page ||
                    !pdfAnchorMatchesPage(anchor, page) ||
                    pdfAnchorPending
                  );
                }
                if (detectLang(path) === "markdown")
                  return !markdownAnchorPending && !projectAnchorMatch?.match(comment);
                return anchorStartIn(fileContent, comment.anchor_content, comment.start_index) < 0;
              })
              .map((comment) => comment.id)
          : [],
      ),
    [
      project,
      fileQuery.data,
      allComments,
      fileContent,
      path,
      projectAnchorMatch,
      markdownAnchorPending,
      pdfAnchorPending,
      pdfBlob,
      pdfTextPages,
    ],
  );
  const viewerSelection = useMemo(() => {
    if (!projectDocument || !activeSelection) return activeSelection;
    if (activeSelection.comment_id && unanchoredIds.has(activeSelection.comment_id)) return null;
    if (!fileQuery.data || markdownAnchorPending) return null;
    const anchor = activeSelection.anchor_content;
    if (!anchor) return activeSelection;
    const restored = activeSelection === restoredDraftSelection.current;
    if (isPdfAnchor(anchor)) {
      const decoded = decodePdfAnchor(anchor);
      const page =
        pdfTextPages.blob === pdfBlob ? pdfTextPages.pages.get(decoded?.page ?? 0) : undefined;
      return fileQuery.data.content_type !== "application/pdf" ||
        !decoded ||
        pdfAnchorPending ||
        activeSelection === stalePdfSelection ||
        (restored && (!page || !pdfAnchorMatchesPage(decoded, page)))
        ? null
        : activeSelection;
    }
    const comment: Comment = {
      ...activeSelection,
      id: "",
      conversation_id: conversationId,
      path,
      body: "",
      status: "draft",
      created_at: 0,
      updated_at: 0,
      created_by: null,
    };
    if (detectLang(path) === "markdown") {
      if (restored && !projectAnchorMatch?.originalRangeMatches(comment)) return null;
      const moved = projectAnchorMatch?.remap(comment);
      if (!moved) return null;
      return moved.start_index === activeSelection.start_index &&
        moved.end_index === activeSelection.end_index
        ? activeSelection
        : { ...activeSelection, start_index: moved.start_index, end_index: moved.end_index };
    }
    const start = anchorStartIn(fileContent, anchor, activeSelection.start_index);
    if (start < 0 || (restored && start !== activeSelection.start_index)) return null;
    return start === activeSelection.start_index
      ? activeSelection
      : { ...activeSelection, start_index: start, end_index: start + anchor.length };
  }, [
    projectDocument,
    activeSelection,
    fileQuery.data,
    markdownAnchorPending,
    unanchoredIds,
    stalePdfSelection,
    pdfAnchorPending,
    pdfTextPages,
    pdfBlob,
    conversationId,
    path,
    projectAnchorMatch,
    fileContent,
  ]);
  const draftAnchorStale = !!(
    project &&
    activeSelection?.anchor_content &&
    fileQuery.data &&
    !markdownAnchorPending &&
    !viewerSelection
  );
  const { open: openComments, addressed: addressedComments } = useMemo(
    () =>
      classifyAndRemapComments(
        allComments.filter((c) => !unanchoredIds.has(c.id)),
        fileContent,
        remapFormatted,
        projectDocument,
      ),
    [allComments, fileContent, remapFormatted, unanchoredIds, projectDocument],
  );
  const documentSelection = useMemo(() => {
    if (!viewedSelection) return viewerSelection;
    const comment = [...openComments, ...addressedComments].find(
      (candidate) => candidate.id === viewedSelection.comment_id,
    );
    return comment
      ? {
          ...viewedSelection,
          start_index: comment.start_index,
          end_index: comment.end_index,
          anchor_content: comment.anchor_content ?? "",
        }
      : null;
  }, [viewedSelection, viewerSelection, openComments, addressedComments]);
  const persistDraft = (body: string) => saveDraft({ body, selection: activeSelection });
  const { ids: addressableCommentIds, fileCount: addressableFileCount } = useAddressableComments(
    conversationId,
    path,
    openComments,
    commentsQuery.data !== undefined,
  );

  // Local state triggers rendering; the WeakSet preserves dismissal across remounts.
  const [dismissedPosition, setDismissedPosition] = useState<FilePosition>();
  const [appliedNavigation, setAppliedNavigation] = useState({ conversationId, path, position });
  const lastNavigationRef = useRef(appliedNavigation);
  const appliedPosition =
    appliedNavigation.conversationId === conversationId && appliedNavigation.path === path
      ? appliedNavigation.position
      : undefined;
  const filePosition =
    appliedPosition !== dismissedPosition && !isFilePositionDismissed(appliedPosition)
      ? appliedPosition
      : undefined;
  const handleSetActiveSelection = useCallback(
    (selection: ActiveSelection | null, explicitSelection = false) => {
      // Comment navigation supersedes a citation, including clicks outside the editor.
      if (selection && filePosition) stopFilePosition(filePosition);
      let nextSelection = selection && withMatchingComment(selection, openComments);
      if (project) setViewedSelection(nextSelection?.comment_id ? nextSelection : null);
      // Reading another comment must not move an unsent draft's anchor.
      if (
        project &&
        !explicitSelection &&
        pendingBodyRef.current &&
        (nextSelection === null || nextSelection.comment_id)
      )
        nextSelection = selectionRef.current;
      setActiveSelection(nextSelection);
      if (project && pendingBodyRef.current)
        saveDraft({ body: pendingBodyRef.current, selection: nextSelection });
      if (selection !== null) {
        commentsInitializedRef.current = true;
        setCommentsOpen(true);
      }
    },
    [filePosition, openComments, project, saveDraft],
  );

  // Apply the linked comment from the URL once per explicit activation.
  // Waits for fileQuery.data so classifyAndRemapComments has run with real content,
  // ensuring activeSelection uses remapped indices that match open comments.
  useEffect(() => {
    if (linkedCommentAppliedRef.current) return;
    if (project && (projectReadDenied || readRecoveryPending)) return;
    const commentId = initialCommentIdRef.current;
    if (!commentId || (fileQuery.data === undefined && !(project && projectFallback))) return;
    let comment = (project ? [...openComments, ...addressedComments] : openComments).find(
      (c) => c.id === commentId,
    );
    if (!comment && project && unanchoredIds.has(commentId))
      comment = allComments.find((candidate) => candidate.id === commentId);
    if (!comment) {
      if (!project || !open || !projectPaging) return;
      setLinkedCommentStatus("Finding linked comment…");
      if (projectPaging.loading) return;
      if (
        projectPaging.error ||
        !projectPaging.hasMore ||
        projectPaging.pageCount >= PROJECT_COMMENT_LINK_MAX_PAGES
      )
        setLinkedCommentStatus("Linked comment could not be resolved.");
      else projectPaging.load();
      return;
    }
    setLinkedCommentStatus(null);
    linkedCommentAppliedRef.current = true;
    commentsInitializedRef.current = true;
    setCommentsOpen(true);
    handleSetActiveSelection({
      start_index: comment.start_index,
      end_index: comment.end_index,
      anchor_content: comment.anchor_content ?? "",
      comment_id: comment.id,
    });
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    fileQuery.data,
    projectFallback,
    projectReadDenied,
    readRecoveryPending,
    openComments,
    addressedComments,
    allComments,
    unanchoredIds,
    linkedCommentId,
    project?.commentActivation,
    open,
    projectPaging?.loading,
    projectPaging?.error,
    projectPaging?.hasMore,
    projectPaging?.pageCount,
  ]);

  // Find-in-file state lifted here so the toolbar button can open it.
  const [searchOpen, setSearchOpen] = useState(false);
  // Bumped on every Cmd+F so the Monaco surfaces re-run find (refocusing its
  // input) when the widget is already open and `searchOpen` can't change.
  const [searchFocusNonce, setSearchFocusNonce] = useState(0);
  const searchInputRef = useRef<HTMLInputElement>(null);
  const findFromMenuRef = useRef(false);
  const closeFindMenu = (event: Event) => {
    if (!findFromMenuRef.current) return;
    findFromMenuRef.current = false;
    event.preventDefault();
    searchInputRef.current?.focus();
  };
  const openSearch = useCallback(() => {
    setSearchOpen((prev) => {
      if (prev) return false;
      setTimeout(() => searchInputRef.current?.focus(), 0);
      return true;
    });
  }, [searchInputRef]);

  // Keyboard shortcut: Alt+← / Alt+→ to navigate between changed files.
  useEffect(() => {
    if (!open || !onNavigateTo || currentNavIdx === -1) return;
    const handler = (e: KeyboardEvent) => {
      if (!syncUrl && !viewerIsActiveSurfaceRef.current) return;
      if (!e.altKey) return;
      if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
      // Don't hijack word-navigation when the user is typing in an input.
      const target = e.target;
      if (
        target instanceof HTMLElement &&
        target.closest('textarea, input, [contenteditable="true"]')
      ) {
        return;
      }
      if (e.key === "ArrowLeft" && prevPath) {
        e.preventDefault();
        guardDirty(() => onNavigateTo(prevPath));
      } else if (e.key === "ArrowRight" && nextPath) {
        e.preventDefault();
        guardDirty(() => onNavigateTo(nextPath));
      }
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [syncUrl, open, onNavigateTo, currentNavIdx, prevPath, nextPath, guardDirty]);

  // Escape exits full screen, keeping the tab open, or else closes the active
  // file tab (when search is not open).
  useEffect(() => {
    if (!open || (!onCloseTab && !onExitFullScreen)) return;
    const handler = (e: KeyboardEvent) => {
      // Full screen hides the chat, so the viewer keeps Escape wherever the user clicked last.
      if (!syncUrl && !viewerIsActiveSurfaceRef.current && !onExitFullScreen) return;
      if (e.key !== "Escape" || e.defaultPrevented) return;
      if (searchOpen) return;
      const target = e.target;
      if (
        target instanceof HTMLElement &&
        target.closest('textarea, input, [contenteditable="true"]')
      ) {
        return;
      }
      e.preventDefault();
      // Leaving full screen keeps the file and its edits, so it needs no confirmation.
      if (onExitFullScreen) onExitFullScreen();
      else if (onCloseTab) guardDirty(onCloseTab);
    };
    window.addEventListener("keydown", handler);
    return () => window.removeEventListener("keydown", handler);
  }, [syncUrl, open, onCloseTab, onExitFullScreen, searchOpen, guardDirty]);

  // View mode toggle — markdown defaults to the rich-text editor, HTML and
  // notebooks to their rendered preview, and everything else to source.
  const lang = detectLang(path);
  const [markdownRouting, setMarkdownRouting] = useState<{
    conversationId: string;
    path: string;
    source: boolean | undefined;
    noPreview: boolean;
    overCommentLimit: boolean;
  }>({ conversationId, path, source: undefined, noPreview: false, overCommentLimit: false });
  // A Markdown file always opens in its default view, so a Preview/Edit/Source
  // choice lasts only for this file visit; persisting it would change how every
  // later Markdown file opens.
  const [markdownMode, setMarkdownMode] = useState<{
    conversationId: string;
    path: string;
    mode: PreviewableViewMode;
  } | null>(null);
  // Choose once per file visit so an autosave crossing the limit cannot
  // replace the editor while it contains newer unsaved edits.
  let markdownSourceFallback = markdownRouting.source;
  let markdownPreviewFallback = markdownRouting.noPreview;
  let markdownOverCommentLimit = markdownRouting.overCommentLimit;
  if (
    markdownRouting.conversationId !== conversationId ||
    markdownRouting.path !== path ||
    (markdownRouting.source === undefined && fileQuery.data !== undefined)
  ) {
    markdownSourceFallback = fileQuery.data
      ? isMarkdownTooLargeForRichView(lang, fileContent)
      : undefined;
    // Truncated Markdown stays read-only: the rich view within its limit, Source above it.
    markdownPreviewFallback =
      !!fileQuery.data && lang === "markdown" && isMarkdownTooLargeForPreview(lang, fileContent);
    // Latched with the other routing so an autosave crossing the limit keeps the editor mounted.
    markdownOverCommentLimit =
      !!fileQuery.data && isMarkdownTooLargeForCommentablePreview(lang, fileContent);
    setMarkdownRouting({
      conversationId,
      path,
      source: markdownSourceFallback,
      noPreview: markdownPreviewFallback,
      overCommentLimit: markdownOverCommentLimit,
    });
    // Reset the per-visit Preview/Edit choice when the file changes.
    if (markdownRouting.conversationId !== conversationId || markdownRouting.path !== path) {
      setMarkdownMode(null);
    }
  }
  // Vega-Lite files preview as a chart, like notebooks: preview or JSON source.
  const chartsEnabled = isFeatureEnabled(useServerInfo(), "vega_lite_charts");
  const isChartFile = chartsEnabled && isVegaLitePath(path);
  const togglesPreviewSource = hasPreviewSourceToggle(path, { chartsEnabled });
  const isPreviewable = (lang === "markdown" && !markdownPreviewFallback) || togglesPreviewSource;
  // Images and PDFs render through CodeViewer's own viewers regardless of view
  // mode; they have no source/diff representation, so diff is suppressed for
  // them (Monaco would otherwise render the base64 payload as garbage text).
  const isImage = isImageFile(path, fileQuery.data?.content_type);
  const isPdf = isPdfFile(path, fileQuery.data?.content_type);
  const isVideo = isVideoFile(path, fileQuery.data?.content_type);
  // 3D models render through CodeViewer's <ModelViewer> — like images and PDFs,
  // they have no meaningful source/diff/preview text representation, so diff is
  // suppressed and they always resolve to the (viewer-owning) source surface.
  const isModel = isModelFile(path, fileQuery.data?.content_type);
  // Excel and Parquet open only on the table: no source, diff or line view.
  const isSpreadsheet = isSpreadsheetPath(path);
  // Binary/base64 files render CodeViewer's "Preview not available" notice, not
  // Monaco — mirrors CodeViewer's own base64/binary-path check.
  const isBinary = fileQuery.data?.encoding === "base64" || isBinaryPath(path);
  // Whether the file appears in the comparison's listing, or else the session's changed files.
  const isChangedFile = comparisonListing
    ? comparisonListing.changed
    : (changedFiles.data?.data.some((f) => f.path === path) ?? false);
  // Types the viewer never shows as a text diff; they get no Δ button and fetch no diff.
  const hasNoDiffView = isImage || isPdf || isVideo || isModel || isSpreadsheet;
  // Show Δ button only for a changed file that has a text diff to show.
  const isDiffAvailable = !hasNoDiffView && isChangedFile;
  // A page with a Changes review shows a changed file's changes there, media included. A
  // deleted file already opens in its diff.
  const showsChangesAction =
    !isDeletedFile && (onShowChanges ? isChangedFile : !isPdf && isDiffAvailable);
  const revealTarget = useRevealTarget(path);
  const openInActions = useOpenInActions(isDeletedFile ? null : path);
  const repositoryContext = useRepositoryContext(conversationId, open && !isDeletedFile);
  const sessionPullRequests = useSessionPullRequests(conversationId);
  const codeHostLink = useMemo(
    () =>
      workspaceFileLink({
        context: repositoryContext.data,
        path,
        // A session PR on a host is evidence that it serves GitHub Enterprise.
        githubHosts: sessionPullRequests.data?.prs
          .filter((pr) => !pr.provider || pr.provider === "github")
          .map((pr) => pr.host),
      }),
    [repositoryContext.data, path, sessionPullRequests.data],
  );

  // Diff is a global toggle — turning it on/off on any file carries over as you
  // navigate to the next file. Source ↔ preview is also shared across previewable
  // files (markdown/html/notebooks), while non-previewable files always render
  // as source.
  // These are app-global *preferences*, persisted to localStorage so they also
  // survive a page refresh (and seed a brand-new conversation). Seed precedence:
  //   1. an explicit ?diff=1 link (shareable override, diff only),
  //   2. the persisted preference,
  //   3. the hardcoded default.
  // Read once on mount so our own writes (and within-tab file navigation) don't
  // re-run the initializers.
  const persistedPrefsRef = useRef(readFileViewPreferences());
  const [diffActive, setDiffActive] = useState(
    () => initialDiffRef.current || persistedPrefsRef.current.diffActive,
  );
  // A comment link shows the file its thread is on, this visit only; the saved preference stays.
  const [commentLinkFileView, setCommentLinkFileView] = useState(linkedCommentId !== undefined);
  // Bypasses handleSetActiveSelection, which would stop the handoff's cited lines from showing.
  useCommentSelectionRequest(
    commentSelection,
    path,
    fileQuery.data && !fileQuery.isFetching && !commentsQuery.isPending && !isEditorDirty
      ? fileContent
      : null,
    (selection) => {
      commentsInitializedRef.current = true;
      setCommentsOpen(true);
      // Keep an unsent comment, and the view: a new selection would clear its text.
      if (pendingBodyRef.current.trim()) {
        toast.error(FINISH_COMMENT_FIRST);
        return;
      }
      setCommentLinkFileView(true);
      setActiveSelection(withMatchingComment(selection, openComments));
    },
  );
  const effectiveDiffActive = (diffActive && !commentLinkFileView) || isDeletedFile;
  const requestedDiff =
    open && isActiveViewport && effectiveDiffActive && !isImage && !isPdf && !isVideo && !isModel;
  // A saved preference also applies to unchanged files; only explicit links skip discovery.
  const linkedDiff =
    requestedDiff &&
    linkedFileRef.current?.conversationId === conversationId &&
    linkedFileRef.current?.path === path;
  // Fetch only a diff the viewer can show, once the file's type is known: until its content
  // loads, the type checks see only the extension.
  const skipsLastCommitDiff = !!comparisonListing || hasNoDiffView || fileQuery.isLoading;
  const lastCommitDiff = useFileDiff(conversationId, skipsLastCommitDiff ? null : path, {
    requested: linkedDiff,
  });
  const diffQuery = comparisonListing ? comparisonListing.query : lastCommitDiff;
  const prepareDiff =
    requestedDiff &&
    (isDiffAvailable || (linkedDiff && changedFiles.data === undefined && !changedFiles.isError));
  useEffect(() => {
    if (!prepareDiff) return;
    void loadMonacoDiffViewer()
      .then((m) => m.prepareDiffEditor(lang))
      .catch(() => {
        // The mounted viewer retries initialization and surfaces load errors.
      });
  }, [prepareDiff, lang]);
  // Shared live with every review, so a choice made in Diffs shows here and isn't written back over.
  const diffLayout = useFileViewPreference("diffLayout");
  const hideWhitespace = useFileViewPreference("hideWhitespace");
  const wrapLines = useFileViewPreference("wrapLines");
  const [previewableViewMode, setPreviewableViewMode] = useState<"editor" | "preview" | "source">(
    () =>
      project
        ? lang === "markdown"
          ? "editor"
          : "preview"
        : persistedPrefsRef.current.previewableViewMode,
  );
  // A ?comment= deep link to a markdown file must open on the rich-text editor
  // so the comment's anchor highlight is visible in context — the whole point
  // of following the link. The editor is forced regardless of the user's sticky
  // preference: the read-only Preview can't render the highlight at all, so a
  // Preview-preferring user would otherwise land on a surface where the comment
  // they came to see isn't shown. The bias is dropped the moment the user picks
  // a mode themselves, and never applies to any other file.
  //
  // This is a separate override rather than a seeded `previewableViewMode`
  // because that state is persisted globally: seeding it to "editor" would write
  // "editor" back to localStorage, clobbering the user's own preference for
  // every later markdown file. It must also be reactive — flipping this override
  // is what re-renders to the chosen surface once the user picks a mode. It's
  // the deep-linked path (not a boolean) so a navigate-away-and-back doesn't
  // re-trigger the bias on the wrong file.
  const [deepLinkBiasPath, setDeepLinkBiasPath] = useState<string | null>(() =>
    initialCommentIdRef.current ? path : null,
  );
  // A data table's or chart's pull toward Source (from a picked comment) belongs
  // to one visit: opening another file or conversation ends it, so coming back
  // opens the preview again. Other files keep their deep-link bias as before.
  const [biasVisit, setBiasVisit] = useState({ conversationId, path });
  if (biasVisit.conversationId !== conversationId || biasVisit.path !== path) {
    setBiasVisit({ conversationId, path });
    if (deepLinkBiasPath !== null && previewHidesComments(deepLinkBiasPath)) {
      setDeepLinkBiasPath(null);
    }
  }

  // The preview's "switch to edit mode" hint opens the editor the file would open in:
  // Source above the rich-editor limit, the rich editor otherwise.
  const handleRequestEditMode = useCallback(() => {
    setDeepLinkBiasPath(null);
    setMarkdownMode({ conversationId, path, mode: markdownSourceFallback ? "source" : "editor" });
  }, [conversationId, path, markdownSourceFallback]);

  // Persist this viewer's own preferences so they survive a refresh. commentsOpen
  // is intentionally excluded — it's contextual (per-open), not a sticky
  // preference. Idempotent on mount (writes back the seeded values). The rest, such as the
  // layout another view just chose, keep their saved value.
  useEffect(() => {
    if (projectDocument) return;
    writeFileViewPreferences({ ...readFileViewPreferences(), diffActive, previewableViewMode });
  }, [diffActive, previewableViewMode, projectDocument]);
  // Markdown supports all three previewable modes but takes them per visit only.
  // HTML and notebooks have no rich-text editor, so their "editor" preference
  // falls back to the rendered preview; "preview" / "source" pass through and
  // carry across those files.
  const markdownVisitMode =
    markdownMode?.conversationId === conversationId && markdownMode.path === path
      ? markdownMode.mode
      : undefined;
  const fileViewMode = resolveFileViewMode({
    isPreviewable,
    lang,
    largeMarkdown: markdownSourceFallback ?? false,
    markdownVisitMode,
    deepLinkedComment: deepLinkBiasPath === path && (!projectDocument || lang !== "markdown"),
    previewHidesComments: previewHidesComments(path),
    preference: previewableViewMode,
  });
  // Citations preserve diff mode; previewable files need source to expose line numbers.
  const viewMode: "editor" | "preview" | "source" | "diff" =
    project && !isPdf && !isImage && !isVideo
      ? !isPreviewable || filePosition
        ? "source"
        : fileViewMode === "editor"
          ? "preview"
          : fileViewMode
      : effectiveDiffActive && isDiffAvailable
        ? "diff"
        : isSpreadsheet
          ? "preview"
          : filePosition
            ? "source"
            : fileViewMode;
  const diffViewActive = viewMode === "diff";
  const spacesEnabled = useSpacesEnabled();
  // The filesystem PUT route has no atomic compare-and-swap, so FileViewer skips automatic
  // source write-back and relies on the scoped session fallback (plus any inline Space ID meta).
  const htmlSpace = useHtmlSpacePromotion({
    enabled:
      spacesEnabled &&
      lang === "html" &&
      Boolean(fileQuery.data && !fileQuery.data.truncated) &&
      !diffViewActive &&
      !isDeletedFile,
    sourceUnsaved: isEditorDirty || saveStatus === "saving",
    html: fileQuery.data?.content ?? null,
    path,
    locatorKey: project
      ? `project:${project.projectId}:${project.file.id}`
      : `session:${conversationId}:${path}`,
  });
  // Keep cited chart and large Markdown source for the visit so clearing the
  // citation cannot drop unsaved edits by returning to Preview.
  const citedPreviewSource = viewMode === "source" && fileViewMode === "preview";
  // A citation into medium Markdown opens its editable Source; pin it so clearing the
  // citation does not return to the rich editor and drop the draft.
  const citedMediumSource =
    viewMode === "source" &&
    fileViewMode === "editor" &&
    lang === "markdown" &&
    markdownOverCommentLimit;
  useEffect(() => {
    if (citedPreviewSource) {
      if (markdownSourceFallback || markdownOverCommentLimit) {
        setMarkdownMode({ conversationId, path, mode: "source" });
      } else if (isChartFile) setDeepLinkBiasPath(path);
    } else if (citedMediumSource) {
      setMarkdownMode({ conversationId, path, mode: "source" });
    }
  }, [
    citedPreviewSource,
    citedMediumSource,
    markdownSourceFallback,
    markdownOverCommentLimit,
    isChartFile,
    conversationId,
    path,
  ]);

  const registerNavigationGuard = useContext(FileViewerContext)?.registerNavigationGuard;
  useLayoutEffect(() => {
    if (!open || !registerNavigationGuard) return;
    return registerNavigationGuard((destination, options, navigate) => {
      if (destination !== path || (options?.line && viewMode === "editor")) {
        guardDirty(navigate);
      } else {
        navigate();
      }
    });
  }, [open, path, viewMode, guardDirty, registerNavigationGuard]);

  useEffect(() => {
    const last = lastNavigationRef.current;
    if (last.position === position && last.path === path && last.conversationId === conversationId)
      return;
    const next = { conversationId, path, position };
    lastNavigationRef.current = next;
    const apply = () => setAppliedNavigation(next);
    // Switching out of the rich-text editor must preserve its unsaved-edit guard.
    if (
      position &&
      viewMode === "editor" &&
      last.path === path &&
      last.conversationId === conversationId
    ) {
      guardDirty(apply, () => dismissFilePosition(position));
    } else {
      apply();
    }
  }, [position, path, conversationId, viewMode, guardDirty]);

  useEffect(() => {
    const el = contentAreaRef.current;
    if (!el || !filePosition) return;
    const stop = () => stopFilePosition(filePosition);
    const events = ["wheel", "touchstart", "pointerdown", "keydown"] as const;
    for (const event of events) el.addEventListener(event, stop, { passive: true, capture: true });
    return () => {
      for (const event of events) el.removeEventListener(event, stop, { capture: true });
    };
  }, [filePosition]);

  // Cmd/Ctrl+F opens find-in-file on the Monaco-backed surfaces (code
  // source/editor and the diff view). Those surfaces would otherwise rely on
  // Monaco's own Cmd+F keybinding, which needs editor DOM focus and does not
  // fire inside the managed (same-root embed) host — so cmd+f silently did
  // nothing there. Driving `searchOpen` runs Monaco's find action imperatively
  // instead, matching how the Shiki/markdown surfaces (handled by their own
  // window listeners in CodeViewer) already open find. Gated to the Monaco
  // surfaces so it never double-handles the CodeViewer-owned ones.
  // The find toggle only reaches a Monaco surface: the diff view, or a non-diff
  // file that CodeViewer renders in Monaco. Exclude the surfaces CodeViewer
  // returns *before* the Monaco block — markdown (rich editor / its own find
  // bar), previews, and the image/PDF/model/binary viewers — otherwise Cmd+F
  // would swallow the browser's find-in-page with no find widget to show.
  const isMonacoFindSurface =
    diffViewActive ||
    ((lang !== "markdown" ||
      ((markdownSourceFallback || markdownOverCommentLimit) && viewMode === "source")) &&
      viewMode !== "preview" &&
      !isImage &&
      !isPdf &&
      !isVideo &&
      !isModel &&
      !isBinary);
  // Cmd+F must open find-in-file only while the file viewer is the surface the
  // user is working in. The viewer stays mounted beside the chat, so `open`
  // alone can't tell them apart, and reading `document.activeElement` at
  // keypress time is unreliable — clicking a non-focusable chat area drops focus
  // to <body>, which reads the same as "nothing focused yet". Instead we track
  // the last surface the user interacted with: seeded to the viewer (opening a
  // file makes it active) and flipped by clicks / focus moves. When the user
  // works in the chat/composer, Cmd+F falls through to the browser's find.
  const viewerIsActiveSurfaceRef = useRef(true);
  const ownsFindShortcut = useCallback(() => viewerIsActiveSurfaceRef.current, []);
  // Mirrors the ref for rendering, which marks the viewer as owning Escape.
  const [viewerIsActiveSurface, setViewerIsActiveSurface] = useState(true);
  useEffect(() => {
    // Opening the viewer (or switching files within it) makes it the active
    // surface again. Keyed on `open` too, so reopening the same path after the
    // user had clicked into the chat re-seeds the ref instead of staying stale.
    if (!open) return;
    viewerIsActiveSurfaceRef.current = true;
    setViewerIsActiveSurface(true);
  }, [open, path]);
  useEffect(() => {
    if (!open) return;
    const track = (e: Event) => {
      const root = viewerRootRef.current;
      const target = e.target;
      if (root !== null && target instanceof Node) {
        viewerIsActiveSurfaceRef.current = root.contains(target);
        setViewerIsActiveSurface(viewerIsActiveSurfaceRef.current);
      }
    };
    window.addEventListener("mousedown", track, true);
    window.addEventListener("focusin", track, true);
    return () => {
      window.removeEventListener("mousedown", track, true);
      window.removeEventListener("focusin", track, true);
    };
  }, [open]);
  useEffect(() => {
    if (!open || !isMonacoFindSurface || projectEdit) return;
    const handler = (e: KeyboardEvent) => {
      if (!(hasCommandModifier(e) && !e.altKey && !e.shiftKey && e.key === "f")) return;
      if (!viewerIsActiveSurfaceRef.current) return;
      // A focused terminal's or review's find takes the key, even after a link in it opened this file.
      if (e.defaultPrevented || isComponentFindActive()) return;
      e.preventDefault();
      e.stopPropagation();
      setSearchOpen(true);
      setSearchFocusNonce((n) => n + 1);
    };
    // Capture phase so the embed claims Cmd+F ahead of the host page's own
    // listeners and the browser's native find (which would search the whole
    // host page, not the file).
    window.addEventListener("keydown", handler, true);
    return () => window.removeEventListener("keydown", handler, true);
  }, [open, isMonacoFindSurface, projectEdit, setSearchOpen]);

  // Reset the toggle when find is closed from inside Monaco (Escape or the
  // widget's ✕) so the next Cmd+F re-opens it instead of no-opping. Shared by
  // the diff view; the non-diff CodeViewer resets its own copy internally.
  const handleSearchHandled = useCallback(() => setSearchOpen(false), [setSearchOpen]);

  // Persist where the reader was in the content area (markdown source, plain
  // text). The view mode is part of the key because each mode renders a
  // different height, so sharing one offset across modes would drop the reader
  // at an unrelated place after a toggle; the namespace is separate from the
  // `viewer:` keys Monaco writes for its own internal scroller.
  const contentScrollKey =
    conversationId && path ? `viewer-content:${conversationId}:${viewMode}:${path}` : null;
  const handleContentScroll = useScrollRestore(
    contentAreaRef,
    contentScrollKey,
    fileQuery.data !== undefined,
    !isFilePositionPending(filePosition),
  );
  // Measure the content area so the split toggle can hide when there isn't
  // enough room for side-by-side. Only observe while the diff is shown — the
  // ref element only exists then, and it's the only mode that cares.
  useEffect(() => {
    const el = contentAreaRef.current;
    if (!el || !diffViewActive || typeof ResizeObserver === "undefined") return;
    const measure = () => setContentWidth(el.getBoundingClientRect().width);
    measure();
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [diffViewActive]);
  // A measured width of 0 (pre-layout, or jsdom) is indistinguishable from
  // "unknown", so treat null/zero as wide enough — only a real sub-threshold
  // measurement hides the toggle, so it never flickers off before layout.
  const splitToggleAvailable =
    contentWidth === null || contentWidth === 0 || contentWidth >= MONACO_SPLIT_BREAKPOINT;
  useEffect(() => {
    if (!projectDocument && viewMode !== "editor") handleDirtyChange(false);
    // Skip on mount — only clear when the user actively switches modes.
    // Clearing on mount would race with the linked-comment effect.
    if (
      !projectDocument &&
      viewModeInitializedRef.current &&
      (viewMode === "editor" || viewMode === "preview")
    ) {
      setActiveSelection(null);
    }
    viewModeInitializedRef.current = true;
  }, [viewMode, handleDirtyChange, projectDocument]);

  // Sync diff state to URL. Skip when already in sync to avoid clobbering ?file=
  // that AppShell writes (React Router v7 BrowserRouter defers via startTransition,
  // so stale searchParams seen here could emit a navigate("?") that strips it).
  useEffect(() => {
    if (!syncUrl || !open || !isActiveViewport) return;
    const wantDiff = diffActive && !commentLinkFileView && isDiffAvailable;
    const hasDiff = searchParams.has("diff");
    if (wantDiff === hasDiff) return; // already in sync — no navigate needed
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev);
        if (wantDiff) {
          next.set("diff", "1");
        } else {
          next.delete("diff");
        }
        return next;
      },
      { replace: true },
    );
  }, [
    syncUrl,
    diffActive,
    commentLinkFileView,
    isDiffAvailable,
    open,
    isActiveViewport,
    searchParams,
    setSearchParams,
  ]);

  // Toolbar actions, declared once and rendered two ways: inline icon buttons
  // when there's room, or rows in an overflow ("⋯") menu when there isn't.
  // `active` drives the inline button's filled variant; it's omitted from the
  // dropdown rows (menu items aren't toggles). The save-status chip is NOT in
  // this list — it stays inline regardless of width.
  //
  // An action can instead carry `options`: a set of mutually-exclusive choices
  // rendered as a single dropdown (a "picker" button inline, a submenu when
  // collapsed) rather than one button per choice. Markdown's view-mode picker
  // (Preview / Edit / Source) uses this so it occupies one toolbar slot.
  interface ToolbarOption {
    key: string;
    label: string;
    tooltip?: string;
    icon: ReactNode;
    onSelect: () => void;
    active: boolean;
    /** Keep the menu open after selecting — for toggles the user may flip in a
     * row (e.g. wrap + whitespace). Action items (Find) omit it so the menu
     * closes as they hand off. */
    keepOpen?: boolean;
    /** Suppress the active check mark — for toggles whose icon already reflects
     * state (e.g. the whitespace eye flips open/closed). */
    noActiveCheck?: boolean;
    /** Chord shown beside the item; omit when the viewer surface doesn't bind it. */
    shortcut?: readonly string[];
    /** Shown, but not selectable, with this reason as its tooltip. */
    disabledReason?: string;
    /** Makes the row a link that opens `href` itself, in place of `onSelect`. */
    link?: { href: string; follow: (event: MouseEvent) => void };
  }
  interface ToolbarAction {
    key: string;
    /** Accessible name for the inline icon button. */
    label: string;
    /** Text label for the inline icon button. */
    textLabel?: string;
    /** Tooltip + dropdown row text; falls back to `label` when omitted. */
    tooltip?: string;
    icon: ReactNode;
    onSelect?: () => void;
    active?: boolean;
    disabled?: boolean;
    disabledLabel?: string;
    /** When set, render a picker (dropdown/submenu) over these mutually
     * exclusive choices instead of a single button. `onSelect` is ignored. */
    options?: ToolbarOption[];
    /** When set, render a menu of independent items (toggles + actions) under a
     * single trigger. Unlike `options`, these are not mutually exclusive and
     * carry no "selected choice" semantics. `onSelect` is ignored. */
    menu?: ToolbarOption[];
    /** Called when `menu` opens, inline or in the collapsed "⋯" overflow. */
    onMenuOpen?: () => void;
  }
  const toolbarActions: ToolbarAction[] = [];
  // The project preview path can end in .txt even when the upload has a binary extension.
  const canEditUpload =
    canEdit &&
    project?.file.kind === "upload" &&
    project.file.type !== "link" &&
    !hasNoTextDiff(project.file.filename) &&
    !isSpreadsheetPath(project.file.filename);
  const projectEditSource = fileQuery.data?.projectEditSource;
  if (canEditUpload && !projectFallback && fileQuery.isSuccess && projectEditSource) {
    toolbarActions.push({
      key: "project-edit",
      label: "Edit",
      icon: <PencilLineIcon className="size-4" />,
      onSelect: () => {
        setSearchOpen(false);
        setProjectEdit(projectEditSource);
      },
    });
  }
  if (onOpenInNewTab)
    toolbarActions.push({
      key: "project-new-tab",
      label: "Open in new tab",
      icon: <SquareArrowOutUpRightIcon className="size-4" />,
      onSelect: onOpenInNewTab,
    });
  if (labelledActions)
    toolbarActions.push({
      key: "project-download",
      disabled: projectReadDenied,
      label: "Download",
      textLabel: "Download",
      icon: <DownloadIcon className="size-4" />,
      onSelect: downloadFile,
    });
  if (
    ((lang === "markdown" && isPreviewable) ||
      (project && !isPdf && !isImage && !isVideo && !projectFallback)) &&
    viewMode !== "diff"
  ) {
    // Markdown is a "view mode" picker over Preview, the rich-text Editor, and raw
    // Source. Large Markdown has no rich editor: Edit opens editable source for
    // this visit. Leaving the editable surface guards its unsaved edits.
    const largeMarkdown = !!markdownSourceFallback;
    const switchTo = (mode: PreviewableViewMode) => {
      // Re-selecting the active mode must not pop a discard dialog for nothing.
      if (mode === viewMode) return;
      // Apply only when the switch proceeds, so a cancelled guard keeps the bias and editor.
      const apply = () => {
        setDeepLinkBiasPath(null);
        dismissFilePosition(position);
        setDismissedPosition(position);
        // Only Markdown takes its mode per visit; other project files (CSV, TSV, ...)
        // still resolve theirs from the shared preference.
        if (lang === "markdown") {
          setMarkdownMode({
            conversationId,
            path,
            mode: largeMarkdown && mode !== "preview" ? "source" : mode,
          });
        } else {
          setPreviewableViewMode(mode);
        }
      };
      // Markdown's rich editor and its source view both hold unsaved edits, so leaving either guards them.
      const holdsEdits =
        lang === "markdown"
          ? viewMode === "editor" || viewMode === "source"
          : viewMode === "editor";
      if (holdsEdits) {
        guardDirty(apply);
      } else {
        apply();
      }
    };
    const modeOption = (
      key: string,
      label: string,
      tooltip: string,
      icon: ReactNode,
      mode: PreviewableViewMode,
    ): ToolbarOption => ({
      key,
      label,
      tooltip,
      icon,
      active: viewMode === mode,
      onSelect: () => switchTo(mode),
    });
    const editIcon = <PencilLineIcon className="size-4" />;
    const modeOptions: ToolbarOption[] = [
      modeOption(
        "md-preview",
        "Preview",
        "Rendered preview",
        <EyeIcon className="size-4" />,
        "preview",
      ),
      largeMarkdown
        ? modeOption(
            project ? "md-source" : "md-edit",
            project ? "Source" : "Edit",
            project
              ? "Raw Markdown source"
              : "Edit Markdown source (too large for the rich text editor)",
            project ? <CodeIcon className="size-4" /> : editIcon,
            "source",
          )
        : modeOption("md-edit", "Edit", "Rich text editor", editIcon, "editor"),
      ...(largeMarkdown
        ? []
        : [
            modeOption(
              "md-source",
              "Source",
              "Raw Markdown source",
              <CodeIcon className="size-4" />,
              "source",
            ),
          ]),
    ];
    const offeredModes = project
      ? modeOptions.filter((option) => option.key !== "md-edit")
      : modeOptions;
    const activeMode = offeredModes.find((o) => o.active) ?? offeredModes[0];
    toolbarActions.push({
      key: "md-view-mode",
      label: `View mode: ${activeMode.label}`,
      textLabel: activeMode.label,
      tooltip: "View mode",
      icon: activeMode.icon,
      options: offeredModes,
    });
  } else if (!projectFallback && togglesPreviewSource && viewMode !== "diff") {
    // HTML, notebooks, data tables and charts have no rich-text editor — a single
    // toggle flips preview ↔ source.
    toolbarActions.push({
      key: "preview",
      label: viewMode === "preview" ? "View source" : "View preview",
      icon:
        viewMode === "preview" ? <CodeIcon className="size-4" /> : <EyeIcon className="size-4" />,
      // Write the absolute target keyed off the RESOLVED viewMode, not the raw
      // stored value: a shared "editor" preference (carried over from a markdown
      // file) resolves to "preview" for HTML, so a functional updater keyed on
      // "editor" would no-op the first click. Keying on viewMode makes one click
      // always reach the other surface.
      onSelect: () =>
        guardDirty(() => {
          dismissFilePosition(position);
          setDismissedPosition(position);
          // An explicit choice ends a ?comment= link's pull toward source.
          setDeepLinkBiasPath(null);
          setPreviewableViewMode(viewMode === "preview" ? "source" : "preview");
        }),
    });
  }
  // HTML artifacts can be popped out into their own browser tab for full-window
  // viewing. The artifact still runs in the same sandboxed, opaque-origin iframe
  // as the in-app preview (isolated from the host app) — just full-screen.
  if (lang === "html" && fileQuery.data && viewMode !== "diff") {
    if (htmlSpace.enabled) {
      const unsavedHint = "Wait for edits to finish saving";
      const actionDisabled = htmlSpace.busy || htmlSpace.sourceUnsaved;
      if (htmlSpace.linkUnresolved) {
        const loading = htmlSpace.linkStatus === "loading";
        toolbarActions.push({
          key: "space-link-unresolved",
          label: loading ? "Checking linked Space…" : "Linked Space unavailable",
          tooltip: loading
            ? "Checking linked Space…"
            : "Couldn’t check linked Space. Use Publish as new Space from the menu to fork.",
          icon: <LayoutGridIcon className="size-4" />,
          disabled: true,
          onSelect: () => undefined,
        });
      } else if (htmlSpace.linkedSpace && htmlSpace.canPublishToLinked) {
        if (htmlSpace.hasUnpublishedChanges) {
          toolbarActions.push({
            key: "space-update",
            label: "Update Space",
            tooltip: htmlSpace.sourceUnsaved
              ? unsavedHint
              : `Update “${htmlSpace.linkedSpace.name}”`,
            textLabel: labelledActions ? "Update Space" : undefined,
            icon: <UploadIcon className="size-4" />,
            disabled: actionDisabled,
            onSelect: () => void htmlSpace.updateLinked(),
          });
        }
        toolbarActions.push({
          key: "space-open",
          label: "Open Space",
          tooltip: `Open “${htmlSpace.linkedSpace.name}”`,
          textLabel: labelledActions ? "Open Space" : undefined,
          icon: <LayoutGridIcon className="size-4" />,
          onSelect: htmlSpace.openLinked,
        });
        if (htmlSpace.linkedSpace.permissions.manage && htmlSpace.canShare) {
          const updateFirst = htmlSpace.hasUnpublishedChanges;
          toolbarActions.push({
            key: "space-share",
            label: updateFirst ? "Update and share" : "Share Space",
            tooltip: htmlSpace.sourceUnsaved
              ? unsavedHint
              : updateFirst
                ? `Update “${htmlSpace.linkedSpace.name}” and share`
                : `Share “${htmlSpace.linkedSpace.name}”`,
            textLabel: labelledActions ? (updateFirst ? "Update and share" : "Share") : undefined,
            icon: <UserPlusIcon className="size-4" />,
            disabled: actionDisabled,
            onSelect: () => void htmlSpace.share(),
          });
        }
      } else {
        if (htmlSpace.linkedSpace && htmlSpace.canReadLinked) {
          toolbarActions.push({
            key: "space-open",
            label: "Open Space",
            tooltip: `Open “${htmlSpace.linkedSpace.name}”`,
            textLabel: labelledActions ? "Open Space" : undefined,
            icon: <LayoutGridIcon className="size-4" />,
            onSelect: htmlSpace.openLinked,
          });
        }
        const publishLabel = htmlSpace.linkedSpace ? "Publish as new Space" : "Publish as Space";
        toolbarActions.push({
          key: "space-publish",
          label: publishLabel,
          tooltip: htmlSpace.sourceUnsaved ? unsavedHint : publishLabel,
          textLabel: labelledActions ? publishLabel : undefined,
          icon: <UploadIcon className="size-4" />,
          disabled: actionDisabled,
          onSelect: () => void htmlSpace.publishNew(),
        });
        if (htmlSpace.canShare) {
          toolbarActions.push({
            key: "space-share",
            label: "Share as Space",
            tooltip: htmlSpace.sourceUnsaved ? unsavedHint : "Publish and share as Space",
            textLabel: labelledActions ? "Share" : undefined,
            icon: <UserPlusIcon className="size-4" />,
            disabled: actionDisabled,
            onSelect: () => void htmlSpace.share(),
          });
        }
      }
    }
    toolbarActions.push({
      key: "open-new-tab",
      label: "Open in new tab",
      icon: <SquareArrowOutUpRightIcon className="size-4" />,
      onSelect: openHtmlInNewTab,
    });
  }
  // Table of contents for markdown preview
  if (!projectDocument && lang === "markdown" && viewMode === "preview") {
    toolbarActions.push({
      key: "toc",
      label: tocOpen ? "Hide table of contents" : "Show table of contents",
      icon: <ListIcon className="size-4" />,
      active: tocOpen,
      onSelect: () => setTocOpen((prev) => !prev),
    });
  }
  // PDFs render through PdfViewer with text-layer comment anchors.
  toolbarActions.push({
    key: "comments",
    label: commentsOpen ? "Hide comments" : "Show comments",
    textLabel: labelledActions ? "Comments" : undefined,
    icon: <MessageSquareTextIcon className="size-4" />,
    active: commentsOpen,
    onSelect: () => {
      commentsInitializedRef.current = true;
      setCommentsOpen((prev) => !prev);
    },
  });
  if (showsChangesAction) {
    const toggleDiff = () =>
      guardDirty(() => {
        dismissFilePosition(position);
        setDismissedPosition(position);
        setCommentLinkFileView(false);
        setDiffActive(viewMode !== "diff");
      });
    // Where the page has a Changes review, the file's changes open there.
    const diffLabels = onShowChanges
      ? { diff: "Open file", file: "Show changes" }
      : { diff: "Exit diff view", file: "Show diff" };
    toolbarActions.push({
      key: "diff",
      label: viewMode === "diff" ? diffLabels.diff : diffLabels.file,
      icon: <FileDiffIcon className="size-4" />,
      active: viewMode === "diff",
      onSelect: onShowChanges && viewMode !== "diff" ? () => guardDirty(onShowChanges) : toggleDiff,
    });
  }
  if (viewMode === "diff" && splitToggleAvailable) {
    toolbarActions.push({
      key: "diff-layout",
      label: diffLayout === "unified" ? "Split view" : "Unified view",
      icon:
        diffLayout === "unified" ? (
          <Columns2Icon className="size-4" />
        ) : (
          <RowsIcon className="size-4" />
        ),
      onSelect: () =>
        writeFileViewPreference("diffLayout", diffLayout === "unified" ? "split" : "unified"),
    });
  }
  // Secondary actions and view toggles share one "⋯" menu to keep the toolbar short; toggles
  // keep it open.
  const settingsMenu: ToolbarOption[] = [
    {
      key: "search",
      label: "Find in file",
      icon: <SearchIcon className="size-4" />,
      active: false,
      onSelect: () => {
        findFromMenuRef.current = !searchOpen;
        openSearch();
      },
      // Cmd+F only opens find on the Monaco and code surfaces (see isMonacoFindSurface).
      shortcut: isMonacoFindSurface ? [MOD_KEY, "F"] : undefined,
    },
    {
      key: "copy-link",
      label: "Copy link to file",
      icon: <Link2Icon className="size-4" />,
      active: false,
      onSelect: copyFileLink,
    },
  ];
  if (
    htmlSpace.enabled &&
    ((htmlSpace.linkedSpace && htmlSpace.canPublishToLinked) || htmlSpace.linkStatus === "error")
  ) {
    settingsMenu.push({
      key: "space-publish-new",
      label: "Publish as new Space",
      icon: <UploadIcon className="size-4" />,
      active: false,
      disabledReason: htmlSpace.sourceUnsaved ? "Wait for edits to finish saving" : undefined,
      onSelect: () => void htmlSpace.publishNew(),
    });
  }
  if (onManageProjectFile && !projectReadDenied)
    settingsMenu.push({
      key: "manage-project-file",
      label: "Manage file…",
      icon: <FolderOpenIcon className="size-4" />,
      active: false,
      onSelect: onManageProjectFile,
    });
  if (revealTarget && !isDeletedFile) {
    settingsMenu.push({
      key: "reveal",
      label: revealLabel(false),
      icon: <FolderOpenIcon className="size-4" />,
      active: false,
      onSelect: () => revealInFileManager(revealTarget),
    });
  }
  if (!labelledActions && !isDeletedFile && (fileQuery.data || isVideo)) {
    settingsMenu.push({
      key: "download",
      label: "Download file",
      tooltip: "Download",
      icon: <DownloadIcon className="size-4" />,
      active: false,
      onSelect: downloadFile,
    });
  }
  // The menu already shows the file in the file manager, so only the editors join it.
  for (const editor of openInActions) {
    if (editor.key === "reveal") continue;
    settingsMenu.push({ ...editor, label: `Open in ${editor.label}`, active: false });
  }
  if (codeHostLink && !isDeletedFile) {
    const { url, unavailableReason } = codeHostLink;
    settingsMenu.push({
      key: "open-on-code-host",
      label: codeHostLink.label,
      icon: <ExternalLinkIcon className="size-4" />,
      active: false,
      disabledReason: unavailableReason,
      link: url
        ? {
            href: url,
            follow: (event) => followLinkWithPopupFallback(event, url, conversationId),
          }
        : undefined,
      // The link row opens it; a disabled row ignores selection.
      onSelect: () => {},
    });
  }
  // One wrap preference covers the source editor and the diff. Other views
  // (rich Markdown, previews, the Shiki source view) already wrap.
  if (isMonacoFindSurface && (diffViewActive || !isDeletedFile)) {
    settingsMenu.push({
      key: "wrap-lines",
      label: "Wrap lines",
      tooltip: "Soft-wrap long lines (no horizontal scroll)",
      icon: <WrapTextIcon className="size-4" />,
      active: wrapLines,
      keepOpen: true,
      onSelect: () => writeFileViewPreference("wrapLines", !wrapLines),
    });
  }
  if (viewMode === "diff") {
    settingsMenu.push({
      key: "hide-whitespace",
      label: "Hide whitespace changes",
      icon: hideWhitespace ? <EyeIcon className="size-4" /> : <EyeOffIcon className="size-4" />,
      active: hideWhitespace,
      keepOpen: true,
      // The eye icon already flips open/closed to show state — no check needed.
      noActiveCheck: true,
      onSelect: () => writeFileViewPreference("hideWhitespace", !hideWhitespace),
    });
  }
  toolbarActions.push({
    key: "view-settings",
    label: project ? "File actions" : "View settings",
    tooltip: labelledActions ? "More" : "View settings",
    icon: <MoreHorizontalIcon className="size-4" />,
    menu: settingsMenu,
    // A push, commit or checkout since the last read changes where Open in GitHub goes.
    onMenuOpen: repositoryContext.refresh,
  });
  if (onShare) {
    toolbarActions.push({
      key: "share-file",
      label: "Share file",
      tooltip: shareDisabledReason ?? "Share file",
      disabledLabel: shareDisabledReason
        ? `Share file disabled: ${shareDisabledReason}`
        : undefined,
      icon: <Share2Icon className="size-4" />,
      disabled: !!shareDisabledReason,
      onSelect: onShare,
    });
  }

  const visibleActions = projectEdit
    ? toolbarActions.filter((action) => action.key === "comments")
    : toolbarActions;
  const showNavButtons = currentNavIdx !== -1 && navigableFiles.length > 1 && !!onNavigateTo;
  const {
    headerRef: toolbarHeaderRef,
    backRef: toolbarBackRef,
    navRef: toolbarNavRef,
    pathMeasureRef: toolbarPathMeasureRef,
    chipRef: toolbarChipRef,
    trailingRef: toolbarTrailingRef,
    measureRef: toolbarMeasureRef,
    collapsed: toolbarCollapsed,
  } = useToolbarOverflow(
    // Re-measure when anything that contributes to the required width changes:
    // the action set (per view mode), the save chip's presence, the prev/next
    // nav cluster's presence, a trailing control's presence, or the file path (its
    // intrinsic width feeds the path-aware title reserve). Each shifts the constants
    // the effect reads.
    [
      visibleActions.map((a) => a.key).join(","),
      `back:${!frameless || mobileOverlay}`,
      `chip:${saveStatus !== "idle"}`,
      `nav:${showNavButtons}`,
      `trailing:${toolbarTrailing !== undefined}`,
      `path:${path}`,
    ].join("|"),
  );

  // A link row opens with the popup fallback; a disabled row keeps its reason readable.
  const renderLinkOrDisabledMenuItem = (item: ToolbarOption) => (
    <SessionActionMenuItem
      key={item.key}
      className="whitespace-nowrap"
      disabledReason={item.disabledReason}
      link={item.link}
      onSelect={item.onSelect}
    >
      {item.icon}
      {item.label}
    </SessionActionMenuItem>
  );

  const renderActionButton = (action: ToolbarAction, interactive: boolean) => {
    const button = (
      <Button
        type="button"
        variant={action.active ? "default" : "ghost"}
        size="icon-sm"
        aria-label={action.disabledLabel ?? action.label}
        disabled={action.disabled}
        tabIndex={interactive ? undefined : -1}
        onClick={interactive ? action.onSelect : undefined}
      >
        {action.icon}
      </Button>
    );
    return action.disabled ? <span className="inline-flex">{button}</span> : button;
  };

  // The expanded inline row — rendered both offscreen (for measurement) and,
  // when it fits, as the visible toolbar. `interactive` is false for the
  // measurement clone so it stays out of the tab order / a11y tree.
  const renderActionButtons = (interactive: boolean) =>
    project?.readRefusalError
      ? null
      : visibleActions.map((action) =>
          action.menu ? (
            // A settings menu: one trigger opening a list of independent items
            // (toggles + actions). Toggles carry `keepOpen` so the menu stays open
            // as the user flips them; actions close it on select.
            <DropdownMenu
              key={action.key}
              onOpenChange={(isOpen) => {
                if (isOpen) action.onMenuOpen?.();
              }}
            >
              <TooltipProvider>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <DropdownMenuTrigger asChild>
                      <Button
                        type="button"
                        variant="ghost"
                        size="icon-sm"
                        aria-label={action.label}
                        tabIndex={interactive ? undefined : -1}
                      >
                        {action.icon}
                      </Button>
                    </DropdownMenuTrigger>
                  </TooltipTrigger>
                  <TooltipContent>{action.tooltip ?? action.label}</TooltipContent>
                </Tooltip>
              </TooltipProvider>
              <DropdownMenuContent
                align="end"
                className="w-auto min-w-40"
                onCloseAutoFocus={closeFindMenu}
              >
                {action.menu.map((item) =>
                  item.link || item.disabledReason ? (
                    renderLinkOrDisabledMenuItem(item)
                  ) : (
                    <DropdownMenuItem
                      key={item.key}
                      className="whitespace-nowrap"
                      onSelect={
                        interactive
                          ? (e) => {
                              if (item.keepOpen) e.preventDefault();
                              item.onSelect();
                            }
                          : undefined
                      }
                    >
                      {item.icon}
                      {item.label}
                      {item.shortcut && (
                        <CompactShortcutKeys keys={item.shortcut} className="ml-auto pl-4" />
                      )}
                      {item.active && !item.noActiveCheck && (
                        <CheckIcon className="ml-auto size-4" />
                      )}
                    </DropdownMenuItem>
                  ),
                )}
              </DropdownMenuContent>
            </DropdownMenu>
          ) : action.options ? (
            // A picker: one trigger opening a menu of mutually-exclusive choices.
            <DropdownMenu key={action.key}>
              <TooltipProvider>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <DropdownMenuTrigger asChild>
                      <Button
                        type="button"
                        variant="ghost"
                        size={action.textLabel ? "sm" : "icon-sm"}
                        aria-label={action.label}
                        tabIndex={interactive ? undefined : -1}
                      >
                        {action.icon}
                        {action.textLabel}
                        <ChevronDownIcon />
                      </Button>
                    </DropdownMenuTrigger>
                  </TooltipTrigger>
                  <TooltipContent>{action.tooltip ?? action.label}</TooltipContent>
                </Tooltip>
              </TooltipProvider>
              <DropdownMenuContent align="end" className="w-auto min-w-40">
                <DropdownMenuLabel>{action.tooltip ?? action.label}</DropdownMenuLabel>
                {action.options.map((option) => (
                  <DropdownMenuItem
                    key={option.key}
                    className={cn("whitespace-nowrap")}
                    onSelect={interactive ? option.onSelect : undefined}
                  >
                    {option.icon}
                    {option.label}
                    {option.active && <CheckIcon className="ml-auto size-4" />}
                  </DropdownMenuItem>
                ))}
              </DropdownMenuContent>
            </DropdownMenu>
          ) : (
            <TooltipProvider key={action.key}>
              <Tooltip>
                <TooltipTrigger asChild>{renderActionButton(action, interactive)}</TooltipTrigger>
                <TooltipContent>{action.tooltip ?? action.label}</TooltipContent>
              </Tooltip>
            </TooltipProvider>
          ),
        );

  const innerContent = (
    <>
      <div
        ref={toolbarHeaderRef}
        hidden={!!project?.readRefusalError}
        style={project?.readRefusalError ? { display: "none" } : undefined}
        className={
          besideSidebar
            ? cn(
                WORKSPACE_TOOLBAR_CLASS,
                "min-w-0 justify-between gap-2",
                WORKSPACE_SIDEBAR_LAYOUT.toolbar,
              )
            : "flex min-w-0 shrink-0 items-center justify-between gap-2 border-b border-border px-4 py-3"
        }
      >
        <div className="flex min-w-0 flex-1 items-center gap-2">
          {toolbarLeading}
          {/* Back button is the dismiss affordance for the mobile full-screen
              overlay only. On desktop the viewer is embedded in the tabbed
              Files rail, where tabs (and their x buttons) own open/close, so
              the back button would be a redundant "exit viewer" mode. */}
          {(!frameless || mobileOverlay) && (
            <div ref={toolbarBackRef} className="shrink-0">
              {/* Esc runs onCloseTab unless Find is open or it exits full screen; the
                  hint applies only when the back button runs that same handler. */}
              <KeyboardShortcutTooltip
                label="Close"
                keys={
                  onCloseTab !== undefined &&
                  onClose === onCloseTab &&
                  !searchOpen &&
                  onExitFullScreen === undefined
                    ? [ESC_KEY]
                    : undefined
                }
              >
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  aria-label="Close file viewer"
                  onClick={() => guardDirty(onClose)}
                >
                  <ArrowLeftIcon className="size-4" />
                </Button>
              </KeyboardShortcutTooltip>
            </div>
          )}
          {showNavButtons && (
            <div ref={toolbarNavRef} className="flex items-center gap-0.5 shrink-0">
              <KeyboardShortcutTooltip label="Previous file" keys={[ALT_KEY, ARROW_LEFT_KEY]}>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  aria-label="Previous file"
                  disabled={!prevPath}
                  onClick={() => prevPath && guardDirty(() => onNavigateTo(prevPath))}
                >
                  <ChevronLeftIcon className="size-4" />
                </Button>
              </KeyboardShortcutTooltip>
              <span className="text-[10px] text-muted-foreground tabular-nums">
                {currentNavIdx + 1}/{navigableFiles.length}
              </span>
              <KeyboardShortcutTooltip label="Next file" keys={[ALT_KEY, ARROW_RIGHT_KEY]}>
                <Button
                  type="button"
                  variant="ghost"
                  size="icon-sm"
                  aria-label="Next file"
                  disabled={!nextPath}
                  onClick={() => nextPath && guardDirty(() => onNavigateTo(nextPath))}
                >
                  <ChevronRightIcon className="size-4" />
                </Button>
              </KeyboardShortcutTooltip>
            </div>
          )}
          {/* Always show the file path/name in the toolbar, in every view. */}
          {pathHeader ?? (
            <TooltipProvider>
              <Tooltip>
                <TooltipTrigger asChild>
                  <button
                    type="button"
                    aria-label={`Copy file path: ${path}`}
                    className="min-w-0 cursor-pointer truncate rounded text-left font-mono text-sm text-muted-foreground hover:text-foreground focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-ring"
                    onClick={() => {
                      const absolutePath = absoluteWorkspacePath(path, workspaceRoot);
                      if (absolutePath === null) {
                        toast.error("Workspace path unavailable");
                        return;
                      }
                      void copyText(absolutePath).then(
                        () => toast.success("File path copied"),
                        () => toast.error("Failed to copy file path"),
                      );
                    }}
                  >
                    {title ?? path}
                  </button>
                </TooltipTrigger>
                <TooltipContent>Copy file path</TooltipContent>
              </Tooltip>
            </TooltipProvider>
          )}
        </div>
        <div
          className="relative flex min-w-0 items-center justify-end gap-1"
          data-testid="FILESTOOLBAR"
        >
          {/* Auto-save status chip (replaces the editor's old Save button).
              Non-idle implies an editable Monaco buffer, so no extra gating.
              Kept outside the responsive switcher — always inline. */}
          <SaveStatusChip status={saveStatus} chipRef={toolbarChipRef} />
          {/* Collapse overflowing actions into "⋯". The offscreen clone measures the full row. */}
          <div className="flex items-center justify-end gap-1">
            {toolbarCollapsed && !project?.readRefusalError ? (
              <DropdownMenu
                onOpenChange={(isOpen) => {
                  // The overflow shows every menu's items, so each one opening applies.
                  if (isOpen) for (const action of visibleActions) action.onMenuOpen?.();
                }}
              >
                <DropdownMenuTrigger asChild>
                  <Button type="button" variant="ghost" size="icon-sm" aria-label="More actions">
                    <MoreHorizontalIcon className="size-4" />
                  </Button>
                </DropdownMenuTrigger>
                <DropdownMenuContent
                  align="end"
                  className="w-auto min-w-40"
                  onCloseAutoFocus={closeFindMenu}
                >
                  {visibleActions.map((action) =>
                    action.options ? (
                      // Keep view-mode choices grouped in a submenu.
                      <DropdownMenuSub key={action.key}>
                        <DropdownMenuSubTrigger className="whitespace-nowrap">
                          {action.icon}
                          {action.tooltip ?? action.label}
                        </DropdownMenuSubTrigger>
                        <DropdownMenuSubContent>
                          {action.options.map((option) => (
                            <DropdownMenuItem
                              key={option.key}
                              className={cn(
                                "whitespace-nowrap",
                                option.active && "bg-muted dark:bg-muted/50",
                              )}
                              onSelect={(e) => {
                                if (option.keepOpen) e.preventDefault();
                                option.onSelect();
                              }}
                            >
                              {option.icon}
                              {option.label}
                              {option.active && !option.noActiveCheck && (
                                <CheckIcon className="ml-auto size-4" />
                              )}
                            </DropdownMenuItem>
                          ))}
                        </DropdownMenuSubContent>
                      </DropdownMenuSub>
                    ) : action.menu ? (
                      // The settings menu's items are already independent
                      // toggles/actions, so flatten them straight into this "⋯"
                      // overflow rather than nesting a "⋯"-in-"⋯" submenu.
                      action.menu.map((option) =>
                        option.link || option.disabledReason ? (
                          renderLinkOrDisabledMenuItem(option)
                        ) : (
                          <DropdownMenuItem
                            key={option.key}
                            className="whitespace-nowrap"
                            onSelect={(e) => {
                              if (option.keepOpen) e.preventDefault();
                              option.onSelect();
                            }}
                          >
                            {option.icon}
                            {option.label}
                            {option.active && !option.noActiveCheck && (
                              <CheckIcon className="ml-auto size-4" />
                            )}
                          </DropdownMenuItem>
                        ),
                      )
                    ) : action.disabled ? (
                      <TooltipProvider key={action.key}>
                        <Tooltip>
                          <TooltipTrigger asChild>
                            <span className="block">
                              <DropdownMenuItem
                                disabled
                                aria-label={action.disabledLabel ?? action.label}
                                className="whitespace-nowrap"
                              >
                                {action.icon}
                                {action.label}
                              </DropdownMenuItem>
                            </span>
                          </TooltipTrigger>
                          <TooltipContent>{action.tooltip ?? action.label}</TooltipContent>
                        </Tooltip>
                      </TooltipProvider>
                    ) : (
                      <DropdownMenuItem
                        key={action.key}
                        className="whitespace-nowrap"
                        onSelect={action.onSelect}
                      >
                        {action.icon}
                        {action.tooltip ?? action.label}
                      </DropdownMenuItem>
                    ),
                  )}
                </DropdownMenuContent>
              </DropdownMenu>
            ) : (
              renderActionButtons(true)
            )}
          </div>
          {toolbarTrailing !== undefined && (
            <div ref={toolbarTrailingRef} className="flex shrink-0 items-center">
              {toolbarTrailing}
            </div>
          )}
          {/* Offscreen measurement clones — rendered out of flow and out of the
              a11y tree purely so the overflow hook can read intrinsic widths
              that don't depend on the live (flex-coupled) layout:
                · the full expanded button row → its scrollWidth,
                · the file path at its natural, unconstrained width → its
                  offsetWidth (drives the path-aware title reserve). */}
          <div
            ref={toolbarMeasureRef}
            aria-hidden
            className="pointer-events-none absolute left-[-9999px] top-0 flex flex-nowrap items-center gap-1"
          >
            {renderActionButtons(false)}
          </div>
          <span
            ref={toolbarPathMeasureRef}
            aria-hidden
            className="pointer-events-none absolute left-[-9999px] top-0 font-mono text-sm whitespace-nowrap"
          >
            {path}
          </span>
        </div>
      </div>

      <BesideSidebarContent beside={besideSidebar}>
        {!project && !fileQuery.data && sandboxResume.status !== "none" && (
          <SandboxResumeNoticeView view={sandboxResume} layout="banner" purpose="open this file" />
        )}
        {fileQuery.isRefetchError && !isDeletedFile && (
          <div
            role="status"
            className="flex shrink-0 items-center gap-2 border-b border-border bg-warning/10 px-4 py-1.5 text-sm text-foreground"
          >
            <AlertTriangleIcon className="size-3.5 shrink-0 text-warning" />
            <span>
              Couldn&apos;t refresh this file (
              {fileQuery.error instanceof Error ? fileQuery.error.message : String(fileQuery.error)}
              ). Showing the last loaded version.
            </span>
          </div>
        )}
        {projectReadDenied && (
          <div>
            <p role="alert">{projectReadError?.message}</p>
            {project?.onRetryRead && (
              <Button
                variant="outline"
                disabled={project.readRecoveryPending}
                onClick={project.onRetryRead}
              >
                Retry file
              </Button>
            )}
          </div>
        )}
        <div className="min-h-0 flex-1 flex flex-col md:flex-row overflow-hidden">
          <div
            ref={contentAreaRef}
            hidden={projectReadDenied}
            inert={projectReadDenied || undefined}
            role={project ? "region" : undefined}
            aria-label={project ? "File preview" : undefined}
            onScroll={handleContentScroll}
            className={cn("flex-1 overflow-y-auto min-w-0", projectReadDenied && "hidden")}
          >
            <RenderErrorBoundary
              name="this file"
              resetKey={JSON.stringify([conversationId, path, viewMode])}
            >
              {project && projectEdit ? (
                <ProjectDocumentEditor
                  {...projectEdit}
                  projectId={project.projectId}
                  fileId={project.file.id}
                  path={path}
                  canEdit={canEditUpload}
                  onDirtyChange={handleDirtyChange}
                  onDone={() => {
                    handleDirtyChange(false);
                    setProjectEdit(null);
                  }}
                />
              ) : projectReadDenied && !isEditorDirty ? null : isDeletedFile &&
                viewMode !== "diff" ? (
                <div className="flex flex-col items-center justify-center gap-2 p-8 text-ui text-muted-foreground">
                  <Trash2Icon className="size-5 opacity-40" />
                  <span>This file has been deleted.</span>
                  {isDiffAvailable && (
                    <span className="text-sm">
                      Click <FileDiffIcon className="inline size-3.5 align-text-bottom" /> to view
                      its previous content.
                    </span>
                  )}
                </div>
              ) : viewMode === "diff" ? (
                // A failed diff fetch (e.g. the diff endpoint returned a
                // git_status_failed 500) surfaces the server's reason instead of
                // hanging on "Loading diff…" forever — diffQuery.data stays
                // undefined on error, which would otherwise read as still-loading.
                diffQuery.isError ? (
                  <div className="flex items-center justify-center p-8 text-destructive text-ui">
                    Failed to load:{" "}
                    {diffQuery.error instanceof Error
                      ? diffQuery.error.message
                      : String(diffQuery.error)}
                  </div>
                ) : // Wait for the diff payload before mounting Monaco. useFileDiff uses
                // null to mean new (before=null) / deleted (after=null) file, so
                // collapsing the not-yet-loaded state into null would mount with the
                // wrong content and mis-set EOL (onMount runs once). Once data is
                // present, pass the real before/after through (legitimate nulls and all).
                !diffQuery.data ? (
                  <div className="flex items-center justify-center p-8 text-muted-foreground text-ui">
                    Loading diff…
                  </div>
                ) : diffQuery.data.baseline_state === "unknown" ? (
                  <div
                    role="status"
                    className="flex items-center justify-center p-8 text-muted-foreground text-ui"
                  >
                    Original content unavailable
                  </div>
                ) : (
                  // Keep viewer state on resize without computing the CSS-hidden copy's diff.
                  isActiveViewport && (
                    <Suspense
                      fallback={
                        <div className="flex items-center justify-center p-8 text-muted-foreground text-ui">
                          Loading diff…
                        </div>
                      }
                    >
                      {/* key={path} remounts per file so onMount re-runs (EOL + comment
                    wiring re-applied) and `ready` resets while the new grammar loads. */}
                      <MonacoDiffViewer
                        position={filePosition}
                        key={path}
                        before={diffQuery.data.before}
                        after={diffQuery.data.after}
                        path={path}
                        layout={diffLayout}
                        hideWhitespace={hideWhitespace}
                        wrapLines={wrapLines}
                        conversationId={conversationId}
                        comments={openComments}
                        activeSelection={documentSelection}
                        onSetActiveSelection={handleSetActiveSelection}
                        pendingBodyRef={pendingBodyRef}
                        attachToAgent={attachToAgent}
                        commentable={comparisonListing?.headIsWorkingCopy ?? true}
                        searchOpen={searchOpen}
                        searchFocusNonce={searchFocusNonce}
                        onSearchHandled={handleSearchHandled}
                      />
                    </Suspense>
                  )
                )
              ) : (
                (!isEditorDirty && projectFallback) || (
                  <CodeViewer
                    onPdfTextLayerReady={project ? handlePdfTextLayerReady : undefined}
                    position={filePosition}
                    conversationId={conversationId}
                    path={path}
                    fileQuery={fileQuery}
                    onDirtyChange={handleDirtyChange}
                    onSaveStatusChange={setSaveStatus}
                    comments={openComments}
                    addressedComments={addressedComments}
                    activeSelection={documentSelection}
                    onSetActiveSelection={handleSetActiveSelection}
                    pendingBodyRef={pendingBodyRef}
                    panelOpen={open}
                    mediaActive={onScreen}
                    searchOpen={searchOpen}
                    setSearchOpen={setSearchOpen}
                    ownsFindShortcut={ownsFindShortcut}
                    searchFocusNonce={searchFocusNonce}
                    searchInputRef={searchInputRef}
                    viewMode={viewMode}
                    markdownSourceFallback={markdownSourceFallback ?? false}
                    markdownOverCommentLimit={markdownOverCommentLimit}
                    wrapLines={wrapLines}
                    tocOpen={tocOpen}
                    onTocToggle={() => setTocOpen((prev) => !prev)}
                    onRequestEditMode={
                      lang === "markdown" && (markdownSourceFallback || markdownOverCommentLimit)
                        ? handleRequestEditMode
                        : undefined
                    }
                    attachToAgent={attachToAgent}
                    htmlSpacePromotion={htmlSpace.enabled ? htmlSpace : undefined}
                  />
                )
              )}
            </RenderErrorBoundary>
          </div>
          {projectDownloadError && !projectReadDenied && (
            <p role="alert">{projectDownloadError.message}</p>
          )}
          {project && projectCommentError && <p role="alert">{projectCommentError.message}</p>}
          {draftAnchorStale && (
            <p role="status" className="p-2 text-muted-foreground">
              Draft is unanchored: the selected text is no longer available. Your comment text is
              kept.
            </p>
          )}
          {project && linkedCommentStatus && !projectReadDenied && (
            <p role="status">{linkedCommentStatus}</p>
          )}
          {(commentsOpen || projectDocument) && !projectReadDenied && (
            <CommentsPanel
              hidden={!commentsOpen}
              comments={
                project
                  ? [
                      ...openComments,
                      ...allComments.filter((c) => c.status === "draft" && unanchoredIds.has(c.id)),
                    ]
                  : openComments
              }
              addressedComments={
                project
                  ? [
                      ...addressedComments,
                      ...allComments.filter(
                        (c) => c.status === "addressed" && unanchoredIds.has(c.id),
                      ),
                    ]
                  : addressedComments
              }
              projectOptions={
                project
                  ? {
                      level: project.level,
                      pendingEdits: pendingCommentEdits.current,
                      selectionTooLong: (activeSelection?.anchor_content.length ?? 0) > 2000,
                      selectionUnavailable: activeSelection !== null && viewerSelection === null,
                      paging: commentsQuery.projectPaging,
                      onClearSelection: () => handleSetActiveSelection(null, true),
                      unanchoredIds,
                      draftBody: savedDraft?.body ?? "",
                      draftSending: !!draftSubmission,
                      editDrafts: savedDraft?.edits ?? {},
                      onEditDraftChange: (id, text) => {
                        saveDraft((current) => {
                          const edits = { ...current.edits };
                          if (text === null) {
                            const { [id]: _removed, ...remaining } = edits;
                            return { edits: remaining };
                          }
                          edits[id] = text;
                          return { edits };
                        });
                      },
                      onDraftChange: persistDraft,
                      onReply: (comment) =>
                        handleSetActiveSelection(
                          {
                            start_index: comment.start_index,
                            end_index: comment.end_index,
                            anchor_content: comment.anchor_content ?? "",
                            comment_id: comment.id,
                          },
                          true,
                        ),
                      onStatus: (comment) => {
                        void writeProjectComment(() =>
                          updateComment.mutateAsync({
                            commentId: comment.id,
                            status: comment.status === "draft" ? "addressed" : "draft",
                          }),
                        );
                      },
                    }
                  : undefined
              }
              activeSelection={activeSelection}
              viewedSelection={viewedSelection ?? activeSelection}
              pendingBodyRef={pendingBodyRef}
              onCopyCommentLink={copyCommentLink}
              onAddComment={(body) => {
                if (project) {
                  if (activeSelection !== null && viewerSelection === null)
                    return Promise.resolve(false);
                  const selection = viewerSelection;
                  if ((selection?.anchor_content.length ?? 0) > 2000) return Promise.resolve(false);
                  const submittedRevision =
                    readProjectFileDraft(project.projectId, project.file.id, project.owner)
                      ?.revision ?? savedDraftRef.current?.revision;
                  const submittedPdfGeneration = pdfAnchorPending
                    ? undefined
                    : pdfAnchorVersion?.generation;
                  const submission = submitProjectFileDraft(
                    project.projectId,
                    project.file.id,
                    project.owner,
                    submittedRevision,
                    () =>
                      writeProjectComment(() =>
                        addComment
                          .mutateAsync({
                            path,
                            body,
                            start_index: selection?.start_index ?? 0,
                            end_index: selection?.end_index ?? 0,
                            anchor_content: selection?.anchor_content || null,
                          })
                          .then((created) => {
                            if (
                              selection &&
                              isPdfAnchor(selection.anchor_content) &&
                              submittedPdfGeneration !== undefined
                            )
                              setPdfAnchorVersion((current) =>
                                current?.generation === submittedPdfGeneration
                                  ? {
                                      ...current,
                                      currentIds: new Set([...current.currentIds, created.id]),
                                    }
                                  : current,
                              );
                            return true;
                          }),
                      ).then((saved) => {
                        return (
                          saved &&
                          acknowledgeProjectFileDraft(
                            project.projectId,
                            project.file.id,
                            project.owner,
                            submittedRevision,
                            body,
                          )
                        );
                      }),
                  );
                  refreshDraftSubmission((version) => version + 1);
                  return submission;
                }
                if (activeSelection == null) return undefined;
                addComment.mutate(
                  {
                    path,
                    start_index: activeSelection.start_index,
                    end_index: activeSelection.end_index,
                    body,
                    anchor_content: activeSelection.anchor_content,
                  },
                  { onSuccess: () => setActiveSelection(null) },
                );
                return undefined;
              }}
              canAddress={canEdit && sender !== null && !project}
              addressCount={addressableCommentIds.length}
              addressFileCount={addressableFileCount}
              onAddressAll={() => {
                if (!sender || addressableCommentIds.length === 0) return;
                sender.mutate({ comment_ids: addressableCommentIds });
              }}
              onClickComment={(comment) => {
                if (unanchoredIds.has(comment.id)) return;
                if (project && detectLang(path) === "markdown") {
                  setMarkdownMode({ conversationId, path, mode: "source" });
                }
                // A data table or chart can't show comment anchors, so picking a comment
                // opens Source as a ?comment= link does; the toggle still reaches the preview.
                if (project || previewHidesComments(path)) setDeepLinkBiasPath(path);
                handleSetActiveSelection({
                  start_index: comment.start_index,
                  end_index: comment.end_index,
                  anchor_content: comment.anchor_content ?? "",
                  comment_id: comment.id,
                });
                // Sync the selected comment into the URL so the address bar is
                // always shareable. AppShell clears this param when the viewer closes.
                if (syncUrl)
                  setSearchParams(
                    (prev) => {
                      const next = new URLSearchParams(prev);
                      if (comment.status === "draft") next.set("comment", comment.id);
                      else next.delete("comment");
                      return next;
                    },
                    { replace: true },
                  );
              }}
              onEditComment={(id, body) => {
                if (project) {
                  const submitted = saveDraft((current) => ({
                    edits: { ...current.edits, [id]: body },
                  }));
                  const submittedRevision = submitted?.editRevisions?.[id];
                  return writeProjectComment(() =>
                    updateComment.mutateAsync({ commentId: id, body }),
                  ).then(
                    (saved) =>
                      saved &&
                      acknowledgeProjectFileEditDraft(
                        project.projectId,
                        project.file.id,
                        project.owner,
                        id,
                        submittedRevision,
                        savedDraftRef.current,
                      ),
                  );
                }
                updateComment.mutate({ commentId: id, body });
                return undefined;
              }}
              onDeleteComment={(id) => {
                if (viewedSelection?.comment_id === id) setViewedSelection(null);
                if (project) {
                  void writeProjectComment(() => deleteComment.mutateAsync(id)).then((saved) => {
                    if (saved)
                      acknowledgeProjectFileEditDraft(
                        project.projectId,
                        project.file.id,
                        project.owner,
                        id,
                        DELETED_PROJECT_FILE_COMMENT,
                        savedDraftRef.current,
                      );
                  });
                } else deleteComment.mutate(id);
                const deleted = [...openComments, ...addressedComments].find((c) => c.id === id);
                if (
                  deleted &&
                  (activeSelection?.comment_id === deleted.id ||
                    (activeSelection?.comment_id == null &&
                      activeSelection?.start_index === deleted.start_index &&
                      activeSelection?.end_index === deleted.end_index))
                )
                  setActiveSelection(null);
              }}
              addressPending={sender?.isPending ?? false}
              canEdit={canEdit}
              readOnlyMessage={
                project ? "You have read-only access to this project's files." : undefined
              }
            />
          )}
        </div>
      </BesideSidebarContent>
      <Dialog
        open={pendingAction !== null}
        onOpenChange={(isOpen) => {
          if (!isOpen) {
            pendingAction?.cancel?.();
            showPendingAction(null);
          }
        }}
      >
        <DialogContent showCloseButton={false}>
          <DialogHeader>
            <DialogTitle>Unsaved changes</DialogTitle>
            <DialogDescription>
              Your edits will be lost if you leave without saving.
            </DialogDescription>
          </DialogHeader>
          <DialogFooter>
            <Button
              variant="outline"
              onClick={() => {
                pendingAction?.cancel?.();
                showPendingAction(null);
              }}
            >
              Keep editing
            </Button>
            <Button
              variant="destructive"
              onClick={() => {
                handleDirtyChange(false);
                pendingAction?.apply();
                showPendingAction(null);
              }}
            >
              Discard changes
            </Button>
          </DialogFooter>
        </DialogContent>
      </Dialog>
      {htmlSpace.shareTarget && (
        <PermissionsModal
          space={htmlSpace.shareTarget}
          open={htmlSpace.shareOpen}
          onOpenChange={htmlSpace.setShareOpen}
        />
      )}
    </>
  );

  // While the viewer is the surface last used, Escape closes its Find bar, or else exits
  // full screen or closes its tab (see above), so page-wide Escape shortcuts leave it alone.
  const ownsEscape =
    open &&
    (onExitFullScreen !== undefined ||
      (viewerIsActiveSurface && (searchOpen || onCloseTab !== undefined)));

  if (frameless) {
    return (
      <div
        ref={setViewerRoot}
        data-testid="file-viewer"
        data-escape-owner={ownsEscape ? "" : undefined}
        style={{ paddingBottom: keyboardInset || undefined }}
        className={cn(
          besideSidebar
            ? cn("bg-background", WORKSPACE_SIDEBAR_LAYOUT.page)
            : "flex flex-col flex-1 min-h-0 overflow-hidden bg-card",
          mobileOverlay && "fixed inset-0 z-50 shadow-lg",
        )}
      >
        {innerContent}
      </div>
    );
  }

  return (
    <aside
      ref={setFramedViewerRoot}
      data-testid="file-viewer"
      data-escape-owner={ownsEscape ? "" : undefined}
      style={{ width: panelWidth, paddingBottom: keyboardInset || undefined }}
      className={cn(
        "flex flex-col overflow-hidden bg-card transition-[translate,border-color,border-width] duration-150 ease-out",
        // Mobile (default): fixed full-screen overlay, slide via translate-x.
        "fixed inset-0 z-50 shadow-lg",
        open ? "translate-x-0" : "translate-x-full",
        // Desktop: static flex sibling; inline width from resize hook.
        "md:relative md:inset-auto md:z-auto md:shadow-none md:translate-x-0 md:shrink-0",
        open ? "md:border-border md:border-l" : "md:w-0 md:border-l-0",
      )}
      aria-hidden={!open}
      data-collapsed={!open || undefined}
    >
      {/* Resize handle — desktop only (mobile is full-screen overlay) */}
      {isDesktop && (
        <div
          {...handleProps}
          className="absolute inset-y-0 left-0 z-10 w-1 cursor-col-resize hover:bg-primary/30 active:bg-primary/50 transition-colors"
        />
      )}
      {open && innerContent}
    </aside>
  );
}

// A file in a workspace Files tab: text in the CodeMirror editor, which saves as it goes, and
// every kind the app's viewer previews (Markdown, HTML, notebooks, tables, media) in that viewer.

import { FileDiffIcon, MessageSquareTextIcon } from "lucide-react";
import {
  type ComponentProps,
  type ReactNode,
  type RefObject,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from "react";
import { toast } from "sonner";

import { SandboxResumeNoticeView } from "@/components/SandboxResumeNotice";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Spinner } from "@/components/ui/spinner";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { useAddressableComments } from "@/hooks/useAddressableComments";
import { CommentSenderProvider, useOptionalCommentSender } from "@/hooks/CommentSenderContext";
import {
  type Comment,
  useAddComment,
  useComments,
  useDeleteComment,
  useUpdateComment,
} from "@/hooks/useComments";
import { useComparisonFileDiff } from "@/hooks/useComparisonFileDiff";
import { useFileContent } from "@/hooks/useFileContent";
import { useSandboxResume } from "@/hooks/useSandboxResume";
import { markCommentsSeen } from "@/hooks/useSeenComments";
import { isFeatureEnabled } from "@/lib/capabilities";
import { useServerInfo } from "@/lib/CapabilitiesContext";
import { useStickyScroll } from "@/lib/fileViewPreferences";
import { fileContentText } from "@/lib/workspaceSidebarSource";
import { isFileComment } from "@/lib/localReviewComments";
import { canCommentLevel, isEditorLevel, isOwnerLevel } from "@/lib/permissionsApi";
import { cn } from "@/lib/utils";
import { CodeMirrorFileEditor } from "@/shell/codeMirror/CodeMirrorFileEditor";
import { classifyAndRemapComments } from "@/shell/commentAnchoring";
import {
  COMMENT_SELECTION_MOVED,
  type CommentSelectionRequest,
  FINISH_COMMENT_FIRST,
  resolveCommentSelection,
  useCommentSelectionRequest,
} from "@/shell/commentSelectionHandoff";
import { CommentsPanel } from "@/shell/CommentsPanel";
import { type ActiveSelection, type SaveStatus, hasRichPreview } from "@/shell/codeViewerHelpers";
import { workspaceFolderName } from "@/shell/breadcrumbPaths";
import { FileBreadcrumbs } from "@/shell/FileBreadcrumbs";
import { FileViewer } from "@/shell/FileViewer";
import { type FilePosition, useWorkspacePaths } from "@/shell/FileViewerContext";
import { SaveStatusChip } from "@/shell/SaveStatusChip";
import { useMarkdownCommentRemap } from "@/shell/useMarkdownCommentRemap";
import { useChatStore } from "@/store/chatStore";

import { WORKSPACE_SIDEBAR_LAYOUT, WORKSPACE_TOOLBAR_CLASS } from "../WorkspaceSidebarLayout";
import { FileActionsMenu } from "./FileActionsMenu";

export const SHOW_CHANGES_LABEL = "Show changes";

/** Asks the user about unsaved edits before the tab moves on: leave, or keep editing. */
export type FilesPageLeaveGuard = () => Promise<"leave" | "cancel">;

export interface FilesPageViewerProps {
  conversationId: string;
  path: string;
  /** A cited line to reveal; a new object reveals it again. */
  position?: FilePosition;
  /** A selection from another view, such as the Changes review, to start a comment on. */
  commentSelection?: CommentSelectionRequest;
  /** The tab is selected and the sidebar is open, so the file stays current. */
  active: boolean;
  /** Shown last in the toolbar, over the tree it toggles. */
  toolbarTrailing?: ReactNode;
  onClose: () => void;
  /** Shows the file's changes, in the Changes review. */
  onShowChanges?: () => void;
  /** Opens a file picked from the path's breadcrumbs; without it they only show the path. */
  onOpenFile?: (path: string) => void;
  /** Leaves the file for the list of every file, from the root at the start of its path. */
  onShowAllFiles?: () => void;
  /** Registers the question the tab asks before it leaves unsaved edits; returns the unregister. */
  registerLeaveGuard?: (guard: FilesPageLeaveGuard) => () => void;
  /** The session's permission level, which limits the app's viewer as it does elsewhere. */
  permissionLevel?: number | null;
  /** A comment whose thread a link opens; the app's viewer shows it, since the editor has no threads. */
  commentId?: string;
  /** Opens a saved comment's thread, from its mark in the text editor or the comment list. */
  onOpenComment?: (commentId: string) => void;
}

export function FilesPageViewer({
  conversationId,
  path,
  position,
  commentSelection,
  active,
  toolbarTrailing,
  onClose,
  onShowChanges,
  onOpenFile,
  onShowAllFiles,
  registerLeaveGuard,
  permissionLevel,
  commentId,
  onOpenComment,
}: FilesPageViewerProps) {
  const { root: workspaceRoot } = useWorkspacePaths();
  // The path as breadcrumbs, each folder listing the files beside it.
  const breadcrumbs = (
    <TooltipProvider>
      <FileBreadcrumbs
        conversationId={conversationId}
        path={path}
        workspaceName={workspaceFolderName(workspaceRoot)}
        onOpenFile={onOpenFile}
        canBrowseOutside={isOwnerLevel(permissionLevel ?? null)}
        onShowAllFiles={onShowAllFiles}
      />
    </TooltipProvider>
  );
  const file = useFileContent(conversationId, path, { visible: active });
  // Joins a read already under way, as when the tab is shown again, instead of restarting it.
  const rereadFile = () => void file.refetch({ cancelRefetch: false });
  const sandbox = useSandboxResume(conversationId);
  const contentType = file.data?.content_type;
  const chartsEnabled = isFeatureEnabled(useServerInfo(), "vega_lite_charts");
  // Rich previews show in the app's viewer, as in the classic panel; it then draws the toolbar row.
  const rich =
    file.data != null &&
    (commentId !== undefined || hasRichPreview(path, contentType, { chartsEnabled }));
  const viewerProps: AppViewerProps = {
    linkedCommentId: commentId,
    commentSelection,
    conversationId,
    path,
    position,
    open: active,
    frameless: true,
    besideSidebar: true,
    toolbarTrailing,
    onShowChanges,
    onClose,
    registerLeaveGuard,
    permissionLevel,
    pathHeader: breadcrumbs,
  };
  const text = file.data && !rich ? fileContentText(file.data) : null;
  const [searchOpen, setSearchOpen] = useState(false);
  // Each Find in file bumps it, so a repeat refocuses a find bar that is already open.
  const [searchFocusNonce, setSearchFocusNonce] = useState(0);
  const [saveStatus, setSaveStatus] = useState<SaveStatus>("idle");
  const [commentsOpen, setCommentsOpen] = useState(false);
  // A rich file, or bytes that aren't text under a name that doesn't say so, has one toolbar
  // row: the app viewer's. Another linked comment opens its thread afresh.
  if (file.data && text === null) return <ComparisonFileViewer key={commentId} {...viewerProps} />;
  // A failed refresh keeps the last content, so an open editor and its edits stay.
  if (file.isError && !file.data) {
    return (
      <UnreadableFile
        viewer={viewerProps}
        message={file.error.message}
        breadcrumbs={breadcrumbs}
        toggle={toolbarTrailing}
      />
    );
  }
  return (
    <FilesPage
      breadcrumbs={breadcrumbs}
      toggle={toolbarTrailing}
      trailing={
        <>
          {text !== null ? <SaveStatusChip status={saveStatus} /> : null}
          {text !== null ? (
            <ToolbarButton
              label={commentsOpen ? "Hide comments" : "Show comments"}
              pressed={commentsOpen}
              onClick={() => setCommentsOpen((open) => !open)}
            >
              <MessageSquareTextIcon aria-hidden="true" />
            </ToolbarButton>
          ) : null}
          {onShowChanges && (
            <ToolbarButton label={SHOW_CHANGES_LABEL} onClick={onShowChanges}>
              <FileDiffIcon aria-hidden="true" />
            </ToolbarButton>
          )}
          {text !== null ? (
            <TooltipProvider>
              <FileActionsMenu
                conversationId={conversationId}
                path={path}
                onFind={() => {
                  setSearchOpen(true);
                  setSearchFocusNonce((nonce) => nonce + 1);
                }}
              />
            </TooltipProvider>
          ) : null}
        </>
      }
    >
      {!file.data || text === null ? (
        <div className="flex flex-1 items-center justify-center">
          {sandbox.status === "none" ? (
            <Spinner aria-label={`Loading ${path}`} />
          ) : (
            <SandboxResumeNoticeView view={sandbox} purpose="open this file" />
          )}
        </div>
      ) : (
        <TextFile
          conversationId={conversationId}
          path={path}
          content={text}
          truncated={file.data.truncated === true}
          settled={!file.isFetching}
          readAt={file.dataUpdatedAt}
          onReread={rereadFile}
          position={position}
          commentSelection={commentSelection}
          active={active}
          commentsOpen={commentsOpen}
          onCommentsOpenChange={setCommentsOpen}
          canEdit={isEditorLevel(permissionLevel ?? null)}
          canComment={canCommentLevel(permissionLevel ?? null)}
          registerLeaveGuard={registerLeaveGuard}
          searchOpen={searchOpen}
          searchFocusNonce={searchFocusNonce}
          onSearchOpenChange={setSearchOpen}
          onSaveStatusChange={setSaveStatus}
          onOpenComment={onOpenComment}
        />
      )}
    </FilesPage>
  );
}

/** An icon button in the page's toolbar, named by its tooltip. */
function ToolbarButton({
  label,
  pressed,
  onClick,
  children,
}: {
  label: string;
  pressed?: boolean;
  onClick: () => void;
  children: ReactNode;
}) {
  return (
    <TooltipProvider>
      <Tooltip>
        <TooltipTrigger asChild>
          <Button
            type="button"
            variant="ghost"
            size="icon-sm"
            aria-label={label}
            aria-pressed={pressed}
            onClick={onClick}
          >
            {children}
          </Button>
        </TooltipTrigger>
        <TooltipContent side="bottom">{label}</TooltipContent>
      </Tooltip>
    </TooltipProvider>
  );
}

/** The page's toolbar row, spanning the tree, over the file beside it. */
function FilesPage({
  breadcrumbs,
  trailing,
  toggle,
  children,
}: {
  breadcrumbs: ReactNode;
  /** The file's controls, at the right. */
  trailing: ReactNode;
  /** Last in the row, over the tree it toggles. */
  toggle: ReactNode;
  children: ReactNode;
}) {
  return (
    <div className={cn("flex min-h-0 flex-col bg-background", WORKSPACE_SIDEBAR_LAYOUT.page)}>
      <div className={cn(WORKSPACE_TOOLBAR_CLASS, WORKSPACE_SIDEBAR_LAYOUT.toolbar)}>
        <div className="flex min-w-0 flex-1">{breadcrumbs}</div>
        {trailing}
        {toggle}
      </div>
      <div className={cn("flex min-h-0 flex-1 flex-col", WORKSPACE_SIDEBAR_LAYOUT.content)}>
        {children}
      </div>
    </div>
  );
}

type AppViewerProps = Omit<ComponentProps<typeof FileViewer>, "comparisonDiff">;

/** The app's viewer, whose diff is the one the Changes review shows under the session's comparison. */
function ComparisonFileViewer(props: AppViewerProps) {
  const comparisonDiff = useComparisonFileDiff(props.conversationId, props.path);
  return <FileViewer {...props} comparisonDiff={comparisonDiff} />;
}

/** A file that couldn't be read: the comparison's diff when it deleted the file, else why. */
function UnreadableFile({
  viewer,
  message,
  breadcrumbs,
  toggle,
}: {
  viewer: AppViewerProps;
  message: string;
  /** The page's own toolbar row, which the app's viewer would otherwise draw. */
  breadcrumbs: ReactNode;
  toggle: ReactNode;
}) {
  const comparisonDiff = useComparisonFileDiff(viewer.conversationId, viewer.path);
  if (comparisonDiff.base === "comparison" && comparisonDiff.deleted) {
    return <FileViewer {...viewer} comparisonDiff={comparisonDiff} />;
  }
  return (
    <FilesPage breadcrumbs={breadcrumbs} trailing={null} toggle={toggle}>
      <p role="alert" className="p-3 text-ui text-destructive">
        Couldn’t open {viewer.path}: {message}
      </p>
    </FilesPage>
  );
}

function TextFile({
  conversationId,
  path,
  content,
  truncated,
  settled,
  readAt,
  onReread,
  position,
  commentSelection,
  active,
  commentsOpen,
  onCommentsOpenChange,
  canEdit,
  canComment,
  registerLeaveGuard,
  searchOpen,
  searchFocusNonce,
  onSearchOpenChange,
  onSaveStatusChange,
  onOpenComment,
}: {
  conversationId: string;
  path: string;
  content: string;
  truncated: boolean;
  settled: boolean;
  /** When `content` was read; `onReread` reads the file again. */
  readAt: number;
  onReread: () => void;
  position?: FilePosition;
  commentSelection?: CommentSelectionRequest;
  /** The tab is selected and the sidebar is open. */
  active: boolean;
  /** The file's comments show beside the editor. */
  commentsOpen: boolean;
  onCommentsOpenChange: (open: boolean) => void;
  canEdit: boolean;
  /** The viewer may comment, as a commenter can without edit access. */
  canComment: boolean;
  registerLeaveGuard?: (guard: FilesPageLeaveGuard) => () => void;
  /** The editor's find bar is open, as from the toolbar's Find in file. */
  searchOpen: boolean;
  searchFocusNonce: number;
  onSearchOpenChange: (open: boolean) => void;
  onSaveStatusChange: (status: SaveStatus) => void;
  onOpenComment?: (commentId: string) => void;
}) {
  const [dirty, setDirty] = useState(false);
  const fileComments = useFileComments(conversationId, path, content);
  // Comments anchor to the saved file, and opening one leaves the editor, so unsaved edits
  // show no marks and a click opens nothing.
  const comments = dirty ? NO_COMMENTS : fileComments.open;
  // The text a new comment is on, which the comment box beside the editor takes.
  const [selection, setSelection] = useState<ActiveSelection | null>(null);
  // The comment being typed, as the panel writes it; whether it has text decides the leave guard.
  const [hasDraft, setHasDraft] = useState(false);
  const [pendingBodyRef] = useState(() => {
    let body = "";
    return {
      get current() {
        return body;
      },
      set current(next: string) {
        body = next;
        setHasDraft(next.trim() !== "");
      },
    };
  });
  // A comment being written stays until it's posted or discarded: what would replace it shows it.
  const keepsDraft = useCallback(() => {
    if (!pendingBodyRef.current.trim()) return false;
    onCommentsOpenChange(true);
    toast.error(FINISH_COMMENT_FIRST);
    return true;
  }, [onCommentsOpenChange, pendingBodyRef]);
  const startComment = useCallback(
    (next: ActiveSelection) => {
      if (keepsDraft()) return;
      setSelection(next);
      onCommentsOpenChange(true);
    },
    [keepsDraft, onCommentsOpenChange],
  );
  // A click on a mark reports the comment's range: a selection on an open comment's text opens
  // its thread, in the app's viewer, and any other selection starts a new comment.
  const selectText = useCallback(
    (next: ActiveSelection) => {
      const clicked = comments.find(
        (comment) =>
          comment.start_index === next.start_index && comment.end_index === next.end_index,
      );
      if (!clicked) startComment(next);
      else if (!keepsDraft()) onOpenComment?.(clicked.id);
    },
    [comments, startComment, keepsDraft, onOpenComment],
  );
  // Another view's selection waits for unsaved edits to save, and for the comments it may be on.
  useCommentSelectionRequest(
    commentSelection,
    path,
    {
      content: settled && !dirty && canComment && fileComments.settled ? content : null,
      readAt,
      reread: onReread,
    },
    selectText,
  );
  // Once shown, the comments stay mounted while hidden, so a comment being written survives.
  const [commentsMounted, setCommentsMounted] = useState(commentsOpen);
  if (commentsOpen && !commentsMounted) setCommentsMounted(true);
  // Comments on screen are read, as the app's viewer counts them for the inbox.
  useEffect(() => {
    if (!active || !commentsOpen) return;
    markCommentsSeen([...fileComments.open, ...fileComments.addressed].map((c) => c.id));
  }, [active, commentsOpen, fileComments.open, fileComments.addressed]);
  // An outside write can move the words: the highlight follows them; the box keeps its selection,
  // since changing it would clear the text typed there.
  const shownSelection = useMemo(() => {
    if (!selection) return null;
    const outcome = resolveCommentSelection(
      { id: "", path, ...selection, text: "", madeAt: 0 },
      content,
    );
    return outcome.kind === "apply" ? outcome.selection : null;
  }, [selection, path, content]);
  const commentOptions = useMemo(
    () => ({
      comments,
      activeSelection: shownSelection,
      pendingBodyRef,
      onSetActiveSelection: (next: ActiveSelection | null) =>
        next ? selectText(next) : setSelection(null),
      canComment,
      // Attaching a selection feeds the agent, which a commenter can't message.
      canMessageAgent: canEdit,
    }),
    [comments, shownSelection, pendingBodyRef, selectText, canComment, canEdit],
  );
  const stickyScroll = useStickyScroll();
  const leave = useLeaveQuestion(UNSAVED_EDITS);
  const leaveComment = useLeaveQuestion(UNSENT_COMMENT);
  const askToLeaveComment = leaveComment.ask;
  // The file stays as the new comment's offsets found it, so they hold until it's posted.
  const composing = selection !== null;
  const discardComment = useCallback(() => {
    pendingBodyRef.current = "";
    setSelection(null);
  }, [pendingBodyRef]);
  useEffect(() => {
    if (!registerLeaveGuard) return undefined;
    if (dirty) return registerLeaveGuard(leave.ask);
    if (!hasDraft) return undefined;
    // A move to another line of this file keeps the page, so a discarded comment goes here.
    return registerLeaveGuard(async () => {
      const answer = await askToLeaveComment();
      if (answer === "leave") discardComment();
      return answer;
    });
  }, [dirty, hasDraft, registerLeaveGuard, leave.ask, askToLeaveComment, discardComment]);
  return (
    <>
      <div className="flex min-h-0 flex-1 flex-col overflow-hidden md:flex-row">
        <div className="flex min-h-0 min-w-0 flex-1 flex-col">
          {composing && (
            <div className="flex shrink-0 items-center gap-2 border-b border-border bg-muted/50 px-3 py-1.5 text-sm text-muted-foreground">
              <span className="min-w-0 flex-1">{COMMENT_LOCKS_FILE}</span>
              <Button type="button" variant="ghost" size="xs" onClick={discardComment}>
                Discard comment
              </Button>
            </div>
          )}
          <CodeMirrorFileEditor
            lockedReason={composing ? COMMENT_LOCKS_FILE : undefined}
            conversationId={conversationId}
            path={path}
            content={content}
            truncated={truncated}
            isSettled={settled}
            position={position}
            wrapLines={false}
            stickyScroll={stickyScroll}
            searchOpen={searchOpen}
            searchFocusNonce={searchFocusNonce}
            onSearchOpened={() => onSearchOpenChange(true)}
            onSearchHandled={() => onSearchOpenChange(false)}
            onDirtyChange={setDirty}
            onSaveStatusChange={onSaveStatusChange}
            commentOptions={commentOptions}
          />
        </div>
        {commentsMounted && (
          <TextFileComments
            hidden={!commentsOpen}
            conversationId={conversationId}
            path={path}
            comments={fileComments.open}
            addressedComments={fileComments.addressed}
            commentsLoaded={fileComments.loaded}
            selection={selection}
            postedSelection={shownSelection}
            onCommentAdded={(submitted) =>
              setSelection((current) => (current === submitted ? null : current))
            }
            onOpenComment={(id) => {
              if (!keepsDraft()) onOpenComment?.(id);
            }}
            pendingBodyRef={pendingBodyRef}
            canEdit={canEdit}
            canComment={canComment}
          />
        )}
      </div>
      {leave.dialog}
      {leaveComment.dialog}
    </>
  );
}

const COMMENT_LOCKS_FILE = "Post or discard the comment you're writing to edit the file.";
const COMMENT_NOT_ADDED = "Couldn't add the comment. Try again.";

interface TextFileCommentsProps {
  hidden: boolean;
  conversationId: string;
  path: string;
  comments: Comment[];
  addressedComments: Comment[];
  commentsLoaded: boolean;
  selection: ActiveSelection | null;
  /** Where the selection's words are now, which is what's posted; null once they're gone. */
  postedSelection: ActiveSelection | null;
  /** The comment on `submitted` was saved. */
  onCommentAdded: (submitted: ActiveSelection) => void;
  pendingBodyRef: RefObject<string>;
  onOpenComment?: (commentId: string) => void;
  canEdit: boolean;
  canComment: boolean;
}

/** The file's comments beside its editor, with a box for a new one on the selection. */
function TextFileComments(props: TextFileCommentsProps) {
  // Address All sends drafts to the session's agent, as the app's viewer does.
  const agentId = useChatStore((state) => state.boundAgentId);
  return (
    <CommentSenderProvider sessionId={props.conversationId} agentId={agentId}>
      <TextFileCommentsPanel {...props} />
    </CommentSenderProvider>
  );
}

function TextFileCommentsPanel({
  hidden,
  conversationId,
  path,
  comments,
  addressedComments,
  commentsLoaded,
  selection,
  postedSelection,
  onCommentAdded,
  pendingBodyRef,
  onOpenComment,
  canEdit,
  canComment,
}: TextFileCommentsProps) {
  const addComment = useAddComment(conversationId);
  const updateComment = useUpdateComment(conversationId);
  const deleteComment = useDeleteComment(conversationId);
  const sender = useOptionalCommentSender();
  const addressable = useAddressableComments(conversationId, path, comments, commentsLoaded);
  return (
    <CommentsPanel
      hidden={hidden}
      comments={comments}
      addressedComments={addressedComments}
      activeSelection={selection}
      pendingBodyRef={pendingBodyRef}
      // A promise keeps the typed text until the comment saves, so a failed save can be retried.
      onAddComment={(body) => {
        if (!selection) return undefined;
        const submitted = selection;
        if (!postedSelection) {
          toast.error(COMMENT_SELECTION_MOVED);
          return Promise.resolve(false);
        }
        const { start_index, end_index, anchor_content } = postedSelection;
        return addComment.mutateAsync({ path, body, start_index, end_index, anchor_content }).then(
          () => {
            onCommentAdded(submitted);
            return true;
          },
          () => {
            toast.error(COMMENT_NOT_ADDED);
            return false;
          },
        );
      }}
      canAddress={canEdit && sender !== null}
      addressCount={addressable.ids.length}
      addressFileCount={addressable.fileCount}
      addressPending={sender?.isPending ?? false}
      onAddressAll={() => {
        if (sender && addressable.ids.length > 0) sender.mutate({ comment_ids: addressable.ids });
      }}
      // A sent comment's card shows it in full, and the app's viewer opens only open threads.
      onClickComment={(comment) => {
        if (comments.some((open) => open.id === comment.id)) onOpenComment?.(comment.id);
      }}
      onEditComment={(id, body) => {
        updateComment.mutate({ commentId: id, body });
      }}
      onDeleteComment={(id) => deleteComment.mutate(id)}
      canEdit={canEdit}
      canComment={canComment}
    />
  );
}

const NO_COMMENTS: readonly Comment[] = [];

/** The file's open and addressed comments, anchored in `content` as the Diffs review does. */
function useFileComments(conversationId: string, path: string, content: string) {
  const commentsQuery = useComments(conversationId, path);
  const fileComments = useMemo(
    () => (commentsQuery.data ?? []).filter(isFileComment),
    [commentsQuery.data],
  );
  const remapFormatted = useMarkdownCommentRemap(fileComments);
  const { open, addressed } = useMemo(
    () => classifyAndRemapComments(fileComments, content, remapFormatted),
    [fileComments, content, remapFormatted],
  );
  return {
    open,
    addressed,
    loaded: commentsQuery.data !== undefined,
    // Loaded or failed: a handed selection needn't wait for comments that won't come.
    settled: !commentsQuery.isPending,
  };
}

const UNSAVED_EDITS = {
  title: "Unsaved changes",
  description: "Your edits will be lost if you leave without saving.",
  keep: "Keep editing",
  discard: "Discard changes",
};
const UNSENT_COMMENT = {
  title: "Unsent comment",
  description: "The comment you're writing will be lost if you leave.",
  keep: "Keep writing",
  discard: "Discard comment",
};

/** A question about losing work, as a promise the tab's leave guard awaits. */
function useLeaveQuestion(text: typeof UNSAVED_EDITS) {
  const [open, setOpen] = useState(false);
  const answer = useRef<((choice: "leave" | "cancel") => void) | null>(null);
  const settle = (choice: "leave" | "cancel") => {
    answer.current?.(choice);
    answer.current = null;
    setOpen(false);
  };
  const ask = useCallback(
    () =>
      new Promise<"leave" | "cancel">((resolve) => {
        answer.current?.("cancel");
        answer.current = resolve;
        setOpen(true);
      }),
    [],
  );
  // An unmount mid-question keeps the edits: nothing is left waiting on it.
  useEffect(() => () => answer.current?.("cancel"), []);
  const dialog = (
    <Dialog open={open} onOpenChange={(isOpen) => !isOpen && settle("cancel")}>
      <DialogContent showCloseButton={false}>
        <DialogHeader>
          <DialogTitle>{text.title}</DialogTitle>
          <DialogDescription>{text.description}</DialogDescription>
        </DialogHeader>
        <DialogFooter>
          <Button variant="outline" onClick={() => settle("cancel")}>
            {text.keep}
          </Button>
          <Button variant="destructive" onClick={() => settle("leave")}>
            {text.discard}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
  return { ask, dialog };
}

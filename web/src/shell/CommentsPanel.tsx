import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
  type RefObject,
} from "react";
import { CheckIcon, Link2Icon, WandSparklesIcon, XIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipProvider, TooltipTrigger } from "@/components/ui/tooltip";
import { useResizableCommentsPanel } from "@/hooks/useResizableCommentsPanel";
import { replaceEmojiShortcodes } from "@/lib/emojiShortcodes";
import { getCurrentUserId, getCurrentAuthorId } from "@/lib/identity";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { isOwnerLevel, LEVEL_MANAGE } from "@/lib/permissionsApi";
import { cn } from "@/lib/utils";
import type { Comment } from "@/hooks/useComments";
import type { ActiveSelection } from "./codeViewerHelpers";
import { displayAnchorContent } from "./pdfCommentHelpers";

function avatarStyle(name: string): { backgroundColor: string; color: string } {
  let hash = 0;
  for (let i = 0; i < name.length; i++) hash = (hash * 31 + name.charCodeAt(i)) >>> 0;
  return { backgroundColor: `hsl(${hash % 360} 60% 50%)`, color: "white" };
}

function formatCommentTime(createdAt: number, now: Date): string {
  const date = new Date(createdAt * 1000);
  const time = date.toLocaleTimeString(undefined, { hour: "numeric", minute: "2-digit" });
  if (date.toDateString() === now.toDateString()) return `${time} Today`;
  const yesterday = new Date(now);
  yesterday.setDate(now.getDate() - 1);
  if (date.toDateString() === yesterday.toDateString()) return `${time} Yesterday`;
  return `${date.toLocaleDateString(undefined, { month: "short", day: "numeric" })} ${time}`;
}

// ---------------------------------------------------------------------------
// CommentsPanel — right panel for adding and viewing comments. Resizable on
// desktop via a left-edge drag handle (see useResizableCommentsPanel); the
// chosen width persists across panel remounts within a session.
// ---------------------------------------------------------------------------

export type { ActiveSelection };

export interface CommentsPanelProps {
  projectOptions?: {
    level: number;
    pendingEdits?: Set<string>;
    selectionTooLong: boolean;
    selectionUnavailable: boolean;
    paging?: {
      hasMore: boolean;
      loading: boolean;
      error?: Error | null;
      retry: () => void;
      load: () => void;
    };
    unanchoredIds: ReadonlySet<string>;
    draftBody: string;
    draftSending?: boolean;
    editDrafts: Record<string, string>;
    onEditDraftChange: (id: string, text: string | null) => void;
    onDraftChange: (body: string) => void;
    onStatus: (comment: Comment) => void;
    onReply: (comment: Comment) => void;
    onClearSelection: () => void;
  };
  comments: Comment[];
  addressedComments: Comment[];
  activeSelection: ActiveSelection | null;
  /** The comment being read, independently of the unsent draft's target. */
  viewedSelection?: ActiveSelection | null;
  /**
   * Adds a comment on the active selection. One that returns a promise keeps the typed text
   * until it resolves `true`, so a failed save can be tried again.
   */
  onAddComment: (body: string) => void | Promise<boolean>;
  onAddressAll: () => void;
  onEditComment: (id: string, body: string) => void | Promise<boolean>;
  onDeleteComment: (id: string) => void;
  onClickComment: (comment: Comment) => void;
  /**
   * When false, "Address All" is disabled: no agent is registered, or the
   * viewer can comment but not message the agent (below edit access).
   */
  canAddress: boolean;
  /** Draft comments "Address All" sends, including other files'. Defaults to `comments.length`. */
  addressCount?: number;
  /** Files those drafts come from. Defaults to 1. */
  addressFileCount?: number;
  addressPending: boolean;
  /**
   * When false, the add-comment form and all edit/delete buttons are hidden
   * (read-only access). When true, the add-comment form is shown, but the
   * per-comment edit/delete buttons appear only on the current user's own
   * comments — see `canModify`. Defaults to `canEdit`, so a caller that
   * passes only canEdit keeps its behavior.
   */
  canComment?: boolean;
  /**
   * Whether the viewer has edit access. Comments with no recorded author can
   * be edited or deleted only by editors, not comment-only collaborators.
   * Defaults to true (single-user mode or owner/editor access).
   */
  canEdit?: boolean;
  /** What the panel says to a viewer who can't comment; the default names a session. */
  readOnlyMessage?: string;
  /**
   * Called when the user clicks the "Copy link" icon on a comment.
   * The caller is responsible for building the URL and writing to clipboard.
   */
  onCopyCommentLink?: (commentId: string) => void;
  /**
   * Shared mutable ref to the current textarea body. CommentsPanel writes to
   * it on every keystroke so MarkdownCommentPlugin can check whether there's
   * a draft before deciding to clear the pending mark on click-away.
   */
  pendingBodyRef?: RefObject<string>;
  /** Fixed wall clock for deterministic embeds and tests. Defaults to now. */
  now?: Date;
  /** Closes the panel. Shown in its header on small screens, where the toolbar toggle is out of reach. */
  onClose?: () => void;
  /** Extra classes for the panel's root, for a caller that sizes it differently. */
  className?: string;
  hidden?: boolean;
}

type Tab = "open" | "addressed";
const TABS: Tab[] = ["open", "addressed"];

function useCommentShortcuts(handleKey: React.KeyboardEventHandler<HTMLTextAreaElement>) {
  // Safari can send the final key without isComposing before compositionend.
  const isComposingRef = useRef(false);
  return {
    onCompositionStart() {
      isComposingRef.current = true;
    },
    onCompositionEnd() {
      isComposingRef.current = false;
    },
    onKeyDown(event: React.KeyboardEvent<HTMLTextAreaElement>) {
      if (isImeCompositionKeyEvent(event, isComposingRef.current)) return;
      handleKey(event);
    },
  };
}

export function CommentsPanel({
  projectOptions,
  comments,
  addressedComments,
  activeSelection,
  viewedSelection,
  onAddComment,
  onAddressAll,
  onEditComment,
  onDeleteComment,
  onClickComment,
  canAddress,
  addressCount = comments.length,
  addressFileCount = 1,
  addressPending,
  canEdit = true,
  canComment = canEdit,
  readOnlyMessage = "You have read-only access to this session.",
  pendingBodyRef,
  onCopyCommentLink,
  now,
  onClose,
  className,
  hidden = false,
}: CommentsPanelProps) {
  const projectComment = projectOptions !== undefined;
  const Composer = projectComment ? "form" : "div";
  const currentTime = now ?? new Date();
  const [sessionBody, setBody] = useState("");
  const body = projectOptions?.draftBody ?? sessionBody;
  const [tab, setTab] = useState<Tab>("open");
  const addCommentTextareaRef = useRef<HTMLTextAreaElement>(null);
  const selectedCardRef = useRef<HTMLDivElement>(null);
  const autoRouteRef = useRef<{ selection: ActiveSelection; tab: Tab } | null>(null);
  const forceReplyOpenRef = useRef(false);
  const pendingReplyFocusRef = useRef(false);
  const replyTo = (comment: Comment) => {
    forceReplyOpenRef.current = true;
    pendingReplyFocusRef.current = true;
    projectOptions?.onReply(comment);
  };
  const { width, containerRef, isDesktop, handleProps } = useResizableCommentsPanel();

  // Editing or deleting a comment is author-only (the backend enforces this
  // too; this just hides the affordances). A comment with no recorded author
  // (legacy comments, or single-user/local mode where currentAuthorId is null)
  // stays editable by any editor, matching the server's `created_by is None`
  // fallback, which requires edit access.
  const currentAuthorId = projectOptions ? getCurrentUserId() : getCurrentAuthorId();
  const canModify = (c: Comment): boolean =>
    canComment && (c.created_by == null ? canEdit : c.created_by === currentAuthorId);
  // Membership, not ``>=``: COMMENT (5) ranks above MANAGE (3) numerically.
  const canDeleteAnyComment =
    projectOptions !== undefined &&
    (projectOptions.level === LEVEL_MANAGE || isOwnerLevel(projectOptions.level));
  const navigationSelection = viewedSelection ?? activeSelection;
  const activeSelectionStart = activeSelection?.start_index;
  const activeSelectionEnd = activeSelection?.end_index;
  const activeCommentId = activeSelection?.comment_id;
  const activeAnchor = activeSelection?.anchor_content;
  // Counts selections, so a save that finishes after the viewer moved on leaves the new text.
  const selectionGeneration = useRef(0);
  const bodyRevision = useRef(0);
  useEffect(
    () => () => {
      selectionGeneration.current += 1;
      bodyRevision.current += 1;
    },
    [projectComment, pendingBodyRef],
  );
  useLayoutEffect(() => {
    if (projectComment && pendingBodyRef) pendingBodyRef.current = body;
  }, [projectComment, pendingBodyRef, body]);
  // While a save is in flight the draft is read-only, so its completion can't erase newer text.
  const [localSaving, setSaving] = useState(false);
  const saving = projectOptions?.draftSending ?? localSaving;

  useEffect(() => {
    selectionGeneration.current += 1;
    setSaving(false);
    if (projectComment) return;
    setBody("");
    if (pendingBodyRef) pendingBodyRef.current = "";
  }, [
    activeSelectionStart,
    activeSelectionEnd,
    activeCommentId,
    activeAnchor,
    pendingBodyRef,
    projectComment,
  ]);

  const submitComment = () => {
    const clear = () => {
      // Project writes acknowledge their submitted draft revision in the viewer.
      if (projectComment) return;
      setBody("");
      if (pendingBodyRef) pendingBodyRef.current = "";
    };
    if (
      !body.trim() ||
      saving ||
      projectOptions?.selectionTooLong ||
      projectOptions?.selectionUnavailable
    )
      return;
    const outcome = onAddComment(body.trim());
    if (outcome && typeof outcome.then === "function") {
      const generation = selectionGeneration.current;
      const revision = bodyRevision.current;
      setSaving(true);
      void outcome.then(
        (saved) => {
          const sameSelection = selectionGeneration.current === generation;
          if (sameSelection) setSaving(false);
          if (saved && (projectComment ? bodyRevision.current === revision : sameSelection))
            clear();
        },
        () => {
          if (selectionGeneration.current === generation) setSaving(false);
        },
      );
    } else {
      clear();
    }
  };

  const addShortcuts = useCommentShortcuts((event) => {
    if (event.key === "Enter" && !event.shiftKey && body.trim() && !saving) {
      event.preventDefault();
      submitComment();
    }
  });

  // Auto-focus the textarea when a new pending selection appears (no existing
  // comment at that range) so the user can start typing immediately.
  useEffect(() => {
    if (activeSelectionStart == null || activeSelectionEnd == null) return;
    if (activeCommentId) return;
    const isExisting = comments.some(
      (c) => c.start_index === activeSelectionStart && c.end_index === activeSelectionEnd,
    );
    if (isExisting) return undefined;
    // rAF ensures the textarea has been rendered before we try to focus it.
    const id = requestAnimationFrame(() => addCommentTextareaRef.current?.focus());
    return () => cancelAnimationFrame(id);
  }, [activeSelectionStart, activeSelectionEnd, activeCommentId, comments]);

  // navigationSelection is FileViewer state and keeps its identity across query
  // refreshes; this guard lets a later manual tab switch stick.
  useEffect(() => {
    if (!navigationSelection) {
      autoRouteRef.current = null;
      return;
    }
    const nextTab =
      navigationSelection?.comment_id &&
      addressedComments.some((c) => c.id === navigationSelection?.comment_id)
        ? "addressed"
        : "open";
    const forceOpen = forceReplyOpenRef.current;
    forceReplyOpenRef.current = false;
    const previous = autoRouteRef.current;
    if (!forceOpen && previous?.selection === navigationSelection && previous.tab === nextTab)
      return;
    autoRouteRef.current = { selection: navigationSelection, tab: nextTab };
    setTab(forceOpen ? "open" : nextTab);
  }, [navigationSelection, navigationSelection?.comment_id, addressedComments]);

  useEffect(() => {
    const textarea = addCommentTextareaRef.current;
    if (tab !== "open" || !pendingReplyFocusRef.current || !textarea) return;
    pendingReplyFocusRef.current = false;
    textarea.focus();
  }, [tab, navigationSelection]);

  // Scroll the active comment's card into view within the panel, so selecting a
  // highlight in the file reveals its card even when the list is long. rAF lets
  // a tab switch render the card first. `block: nearest` avoids scrolling when
  // it's already visible.
  useEffect(() => {
    if (!navigationSelection) return;
    const id = requestAnimationFrame(() =>
      selectedCardRef.current?.scrollIntoView({ block: "nearest", behavior: "smooth" }),
    );
    return () => cancelAnimationFrame(id);
  }, [navigationSelection, tab]);

  const isSelectedComment = (comment: Comment): boolean =>
    navigationSelection?.comment_id
      ? navigationSelection?.comment_id === comment.id
      : comment.status === "draft" &&
        navigationSelection?.start_index === comment.start_index &&
        navigationSelection?.end_index === comment.end_index;
  // This panel lists only the open file's drafts, so name the wider scope when there is one.
  const addressesOtherFiles = addressCount > comments.length;
  const addressScope =
    `Sends ${addressCount} draft comment${addressCount === 1 ? "" : "s"} ` +
    `from ${addressFileCount} file${addressFileCount === 1 ? "" : "s"}`;

  return (
    <>
      {/* Divider gutter owning the resize interaction — desktop only (mobile
          stacks the panel full-width below). A real flex child BETWEEN the
          viewer and the panel, outside both scroll containers, so its
          invisible hit slivers overhang each neighbor by only a few px
          instead of sitting over the viewer's scrollbar or the panel's
          header/tabs/cards. */}
      {isDesktop && !hidden && (
        <div
          {...handleProps}
          className="relative z-10 w-1 shrink-0 cursor-col-resize hover:bg-primary/30 active:bg-primary/50 data-dragging:bg-primary/50 transition-colors"
        />
      )}
      <div
        ref={containerRef}
        data-testid="comments-panel"
        hidden={hidden}
        style={isDesktop && width != null ? { width } : undefined}
        className={cn(
          "relative flex shrink-0 flex-col overflow-hidden border-border w-full h-64 border-t md:h-auto md:border-t-0 md:border-l",
          className,
          hidden && "hidden",
        )}
      >
        {/* Header — fixed height so layout doesn't shift when button is hidden */}
        <div className="flex h-11 shrink-0 items-center justify-between px-3 border-b border-border">
          <span className="text-sm font-semibold">Comments</span>
          <div className="flex items-center gap-1">
            {tab === "open" && !projectOptions && (
              <TooltipProvider>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <Button
                      type="button"
                      variant="outline"
                      size="xs"
                      className="rounded-full px-3 gap-1.5"
                      disabled={!canAddress || addressCount === 0 || addressPending}
                      onClick={onAddressAll}
                    >
                      <WandSparklesIcon className="size-3.5" />
                      {addressesOtherFiles ? (
                        `Address All (${addressCount})`
                      ) : (
                        <>
                          Address All
                          {addressCount > 0 && (
                            <span className="rounded-full bg-muted px-1.5 text-[10px] tabular-nums">
                              {addressCount}
                            </span>
                          )}
                        </>
                      )}
                    </Button>
                  </TooltipTrigger>
                  {addressesOtherFiles && <TooltipContent>{addressScope}</TooltipContent>}
                </Tooltip>
              </TooltipProvider>
            )}
            {onClose && !isDesktop && (
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                aria-label="Close comments"
                className="mobile-touch-target"
                onClick={onClose}
              >
                <XIcon className="size-4" />
              </Button>
            )}
          </div>
        </div>

        {/* Tabs */}
        <div className="flex shrink-0 border-b border-border">
          {TABS.map((t) => {
            const count = t === "open" ? comments.length : addressedComments.length;
            return (
              <button
                key={t}
                type="button"
                className={cn(
                  "flex-1 py-1.5 text-sm font-medium capitalize transition-colors cursor-pointer",
                  tab === t
                    ? "border-b-2 border-primary text-foreground"
                    : "text-muted-foreground hover:text-foreground",
                )}
                onClick={() => setTab(t)}
              >
                {t === "open" ? "Open" : projectOptions ? "Resolved" : "Sent"}
                {count > 0 && (
                  <span className="ml-1 rounded-full bg-muted px-1.5 py-0.5 text-[10px] tabular-nums">
                    {count}
                  </span>
                )}
              </button>
            );
          })}
        </div>

        {!canComment && (
          <div className="shrink-0 border-b border-border px-3 py-2 text-sm text-muted-foreground">
            {readOnlyMessage}
          </div>
        )}

        <div className="flex-1 overflow-y-auto">
          {/* Input section — shown for a pending selection with no open comment at the same range */}
          {tab === "open" &&
            (projectOptions ||
              (activeSelection != null &&
                activeCommentId == null &&
                !comments.some(
                  (c) =>
                    c.start_index === activeSelection.start_index &&
                    c.end_index === activeSelection.end_index,
                ))) &&
            (canComment ? (
              <Composer
                className="space-y-2 border-b border-border px-3 py-2"
                onSubmit={
                  projectComment
                    ? (event) => {
                        event.preventDefault();
                        submitComment();
                      }
                    : undefined
                }
              >
                {projectOptions &&
                  activeSelection &&
                  (activeSelection.start_index !== 0 ||
                    activeSelection.end_index !== 0 ||
                    activeSelection.anchor_content) && (
                    <div className="text-xs">
                      Comment on selected range ({activeSelection.start_index}–
                      {activeSelection.end_index})
                      <Button
                        type="button"
                        size="xs"
                        variant="ghost"
                        onClick={projectOptions.onClearSelection}
                      >
                        Clear selection
                      </Button>
                    </div>
                  )}
                {activeSelection?.anchor_content && (
                  <div className="truncate rounded bg-muted/40 px-2 py-1 font-mono text-[10px] text-muted-foreground">
                    <span className="text-foreground/60">Selection: </span>
                    {displayAnchorContent(activeSelection.anchor_content).split("\n")[0]}
                  </div>
                )}
                <textarea
                  ref={addCommentTextareaRef}
                  className="w-full resize-none rounded border border-border bg-background px-2 py-1.5 text-sm placeholder:text-muted-foreground"
                  rows={3}
                  aria-label={projectOptions ? "File comment" : undefined}
                  placeholder="Add a comment…"
                  value={body}
                  readOnly={saving}
                  aria-busy={saving || undefined}
                  onChange={(e) => {
                    bodyRevision.current += 1;
                    setBody(e.target.value);
                    projectOptions?.onDraftChange(e.target.value);
                    if (pendingBodyRef) pendingBodyRef.current = e.target.value;
                  }}
                  {...addShortcuts}
                />
                <Button
                  type="button"
                  size="xs"
                  className="w-full"
                  disabled={
                    !body.trim() ||
                    saving ||
                    projectOptions?.selectionTooLong ||
                    projectOptions?.selectionUnavailable
                  }
                  onClick={submitComment}
                >
                  {saving ? "Saving…" : projectOptions ? "Post comment" : "Add Comment"}
                </Button>
              </Composer>
            ) : null)}

          {projectOptions?.paging?.error && (
            <div role="alert" className="p-3 text-sm text-destructive">
              {projectOptions.paging.error.message}
              <Button
                disabled={projectOptions.paging.loading}
                onClick={projectOptions.paging.retry}
              >
                Retry comments
              </Button>
            </div>
          )}
          {projectOptions?.paging?.hasMore && (
            <Button disabled={projectOptions.paging.loading} onClick={projectOptions.paging.load}>
              Load more comments
            </Button>
          )}
          {projectOptions?.selectionUnavailable && (
            <p role="status" className="p-2 text-muted-foreground">
              Select current text or clear the selection before posting. Your comment text is kept.
            </p>
          )}
          {projectOptions?.selectionTooLong && (
            <p role="alert" className="p-2 text-destructive">
              Select a smaller range, or clear selection to comment on the whole file (up to 2,000
              quoted characters).
            </p>
          )}
          {/* Comment list */}
          {tab === "open" ? (
            comments.length === 0 ? (
              <div className="flex items-center justify-center p-8 text-sm text-muted-foreground">
                {projectOptions?.paging?.error ? null : "No open comments."}
              </div>
            ) : (
              <div className="space-y-2 p-3">
                {comments.map((c) => {
                  const isSelected = isSelectedComment(c);
                  return (
                    <CommentCard
                      key={c.id}
                      comment={c}
                      isSelected={isSelected}
                      cardRef={isSelected ? selectedCardRef : undefined}
                      onClick={() => onClickComment(c)}
                      onDelete={
                        canModify(c) || canDeleteAnyComment
                          ? () => onDeleteComment(c.id)
                          : undefined
                      }
                      onEdit={canModify(c) ? (newBody) => onEditComment(c.id, newBody) : undefined}
                      onCopyLink={onCopyCommentLink ? () => onCopyCommentLink(c.id) : undefined}
                      unanchored={projectOptions?.unanchoredIds.has(c.id)}
                      onStatus={
                        projectOptions && canEdit ? () => projectOptions.onStatus(c) : undefined
                      }
                      editDraft={projectOptions?.editDrafts[c.id]}
                      onEditDraftChange={
                        projectOptions
                          ? (text) => projectOptions.onEditDraftChange(c.id, text)
                          : undefined
                      }
                      onReply={projectOptions && canEdit ? () => replyTo(c) : undefined}
                      projectComment={!!projectOptions}
                      pendingEdits={projectOptions?.pendingEdits}
                      now={currentTime}
                    />
                  );
                })}
              </div>
            )
          ) : addressedComments.length === 0 ? (
            <div className="flex items-center justify-center p-8 text-sm text-muted-foreground">
              {projectOptions ? "No resolved comments." : "No sent comments."}
            </div>
          ) : (
            <div className="space-y-2 p-3">
              {addressedComments.map((c) => {
                const isSelected = isSelectedComment(c);
                return (
                  <CommentCard
                    key={c.id}
                    comment={c}
                    isSelected={isSelected}
                    cardRef={isSelected ? selectedCardRef : undefined}
                    onClick={() => onClickComment(c)}
                    onDelete={
                      canModify(c) || canDeleteAnyComment ? () => onDeleteComment(c.id) : undefined
                    }
                    onEdit={
                      projectOptions && canModify(c)
                        ? (newBody) => onEditComment(c.id, newBody)
                        : undefined
                    }
                    onCopyLink={onCopyCommentLink ? () => onCopyCommentLink(c.id) : undefined}
                    unanchored={projectOptions?.unanchoredIds.has(c.id)}
                    onStatus={
                      projectOptions && canEdit ? () => projectOptions.onStatus(c) : undefined
                    }
                    editDraft={projectOptions?.editDrafts[c.id]}
                    onEditDraftChange={
                      projectOptions
                        ? (text) => projectOptions.onEditDraftChange(c.id, text)
                        : undefined
                    }
                    onReply={projectOptions && canEdit ? () => replyTo(c) : undefined}
                    projectComment={!!projectOptions}
                    pendingEdits={projectOptions?.pendingEdits}
                    now={currentTime}
                  />
                );
              })}
            </div>
          )}
        </div>
      </div>
    </>
  );
}

// ---------------------------------------------------------------------------
// CommentCard — single comment in a bordered card with inline edit support
// ---------------------------------------------------------------------------

interface CommentCardProps {
  pendingEdits?: Set<string>;
  editDraft?: string;
  onEditDraftChange?: (text: string | null) => void;
  onReply?: () => void;
  projectComment?: boolean;
  unanchored?: boolean;
  onStatus?: () => void;
  comment: Comment;
  isSelected?: boolean;
  /** Set on the currently-selected card so the panel can scroll it into view. */
  cardRef?: RefObject<HTMLDivElement | null>;
  onClick?: () => void;
  onEdit?: (body: string) => void | Promise<boolean>;
  onDelete?: () => void;
  onCopyLink?: () => void;
  now: Date;
}

export function hasPendingCommentEdit(editBody: string | undefined, currentBody: string) {
  return editBody !== undefined && editBody !== currentBody;
}

function CommentCard({
  pendingEdits,
  editDraft,
  onEditDraftChange,
  projectComment,
  onReply,
  unanchored,
  onStatus,
  comment: c,
  isSelected,
  cardRef,
  onClick,
  onEdit,
  onDelete,
  onCopyLink,
  now,
}: CommentCardProps) {
  const [editing, setEditing] = useState(editDraft !== undefined);
  const [editSaving, setEditSaving] = useState(false);
  // A restored draft seeds the edit, so the unsaved-edit guard counts it too.
  const [editBody, setEditBody] = useState(editDraft ?? c.body);
  useLayoutEffect(() => {
    if (!pendingEdits || !editing || !hasPendingCommentEdit(editBody, c.body)) return;
    pendingEdits.add(c.id);
    return () => {
      pendingEdits.delete(c.id);
    };
  }, [pendingEdits, editing, editBody, c.body, c.id]);
  const startEdit = useCallback(() => {
    setEditBody(editDraft ?? c.body);
    setEditing(true);
  }, [editDraft, c.body]);
  const previousEditDraft = useRef(editDraft);
  useLayoutEffect(() => {
    const previous = previousEditDraft.current;
    previousEditDraft.current = editDraft;
    if (!projectComment || previous === editDraft) return;
    if (editDraft === undefined) setEditing(false);
    else if (previous === undefined && (!editing || !hasPendingCommentEdit(editBody, c.body)))
      startEdit();
  }, [projectComment, editDraft, editing, editBody, c.body, startEdit]);
  const editGeneration = useRef(0);
  useEffect(
    () => () => {
      editGeneration.current += 1;
    },
    [],
  );
  const editBodyRef = useRef(editBody);
  editBodyRef.current = editBody;
  // Display only: editing still shows the body as typed.
  const displayBody = useMemo(() => replaceEmojiShortcodes(c.body), [c.body]);
  const textareaRef = useRef<HTMLTextAreaElement>(null);
  const [linkCopied, setLinkCopied] = useState(false);
  const linkCopiedTimerRef = useRef<number>(0);

  // Google-Docs-style "Show more": collapse a long body to a few lines and
  // reveal a toggle only when it actually overflows. `clamped` is measured
  // while collapsed and re-checked on width changes (the panel is resizable).
  const bodyRef = useRef<HTMLParagraphElement>(null);
  const [expanded, setExpanded] = useState(false);
  const [clamped, setClamped] = useState(false);

  useEffect(
    () => () => {
      window.clearTimeout(linkCopiedTimerRef.current);
    },
    [],
  );

  useLayoutEffect(() => {
    const el = bodyRef.current;
    if (!el || editing || expanded) return;
    const measure = () => setClamped(el.scrollHeight > el.clientHeight + 1);
    measure();
    if (typeof ResizeObserver === "undefined") return;
    const ro = new ResizeObserver(measure);
    ro.observe(el);
    return () => ro.disconnect();
  }, [c.body, editing, expanded]);

  // Collapse when switching comments so a long body never opens pre-expanded.
  useEffect(() => {
    setExpanded(false);
  }, [c.id]);

  const statusLabel = c.status === "addressed" ? (projectComment ? "Resolved" : "Sent") : null;

  function cancelEdit() {
    setEditing(false);
    onEditDraftChange?.(null);
  }

  function saveEdit() {
    if (!projectComment) {
      if (editBody.trim()) onEdit?.(editBody.trim());
      setEditing(false);
      return;
    }
    if (!onEdit || !editBody.trim() || editSaving) return;
    const result = onEdit(editBody.trim());
    if (result && typeof result.then === "function") {
      setEditSaving(true);
      const generation = editGeneration.current;
      void result.then((saved) => {
        if (generation !== editGeneration.current) return;
        setEditSaving(false);
        if (saved && editBodyRef.current === editBody) {
          setEditing(false);
        }
      });
    } else setEditing(false);
  }

  const editShortcuts = useCommentShortcuts((event) => {
    if (event.key === "Enter" && (event.metaKey || event.ctrlKey)) saveEdit();
    if (event.key === "Escape") cancelEdit();
  });

  return (
    <div
      ref={cardRef}
      className={cn(
        "rounded-lg border p-3 space-y-2 transition-colors",
        isSelected
          ? "border-primary bg-primary/10 ring-1 ring-primary/30 cursor-default"
          : "border-border bg-muted/20 cursor-pointer hover:border-foreground/20",
      )}
      onClick={() => {
        if (!editing) onClick?.();
      }}
    >
      {unanchored && (
        <p className="text-xs text-muted-foreground">
          Unanchored — the selected text is no longer available.
        </p>
      )}
      {/* Anchor */}
      {c.anchor_content && (
        <p className="truncate font-mono text-sm text-muted-foreground">
          {displayAnchorContent(c.anchor_content)}
        </p>
      )}

      {/* Comment body — click to edit */}
      {editing ? (
        <div className="space-y-1.5">
          <textarea
            ref={textareaRef}
            className="w-full resize-none rounded border border-border bg-background px-2 py-1.5 text-sm focus:outline-none focus:ring-1 focus:ring-ring"
            rows={3}
            aria-label={projectComment ? "Edit file comment" : undefined}
            value={editBody}
            onChange={(e) => {
              setEditBody(e.target.value);
              onEditDraftChange?.(e.target.value);
            }}
            {...editShortcuts}
          />
          <div className="flex gap-1.5">
            <Button
              type="button"
              size="xs"
              aria-label={projectComment ? "Save comment" : undefined}
              disabled={!editBody.trim() || editSaving || (projectComment && !onEdit)}
              onClick={saveEdit}
            >
              Save
            </Button>
            <Button type="button" size="xs" variant="ghost" onClick={cancelEdit}>
              Cancel
            </Button>
          </div>
        </div>
      ) : (
        <div className="space-y-1">
          <p
            ref={bodyRef}
            className={cn(
              "text-sm leading-relaxed text-foreground break-words whitespace-pre-wrap",
              !expanded && "line-clamp-4",
            )}
          >
            {displayBody}
          </p>
          {(clamped || expanded) && (
            <button
              type="button"
              aria-expanded={expanded}
              className="cursor-pointer text-[10px] font-medium text-link hover:underline"
              onClick={(e) => {
                e.stopPropagation();
                setExpanded((v) => !v);
              }}
            >
              {expanded ? "Show less" : "Show more"}
            </button>
          )}
        </div>
      )}

      {/* Footer: user/time on left, actions on right */}
      {!editing && (
        <div
          className={
            projectComment ? "flex flex-col gap-2" : "flex items-end justify-between gap-2"
          }
        >
          <div className="flex min-w-0 flex-col gap-0.5">
            <div className="flex min-w-0 items-center gap-1.5">
              <span
                className="inline-flex size-4 shrink-0 items-center justify-center rounded-full text-[8px] font-semibold uppercase"
                style={avatarStyle(c.created_by ?? "You")}
              >
                {(c.created_by ?? "Y")[0].toUpperCase()}
              </span>
              <TooltipProvider>
                <Tooltip>
                  <TooltipTrigger asChild>
                    <span className="truncate text-sm text-muted-foreground">
                      {c.created_by ?? "You"}
                    </span>
                  </TooltipTrigger>
                  <TooltipContent>{c.created_by ?? "You"}</TooltipContent>
                </Tooltip>
              </TooltipProvider>
            </div>
            <span className="text-[10px] text-muted-foreground/70">
              {formatCommentTime(c.created_at, now)}
            </span>
            {statusLabel && (
              <span className="rounded bg-muted px-1.5 py-0.5 text-[10px] w-fit">
                {statusLabel}
              </span>
            )}
          </div>
          {(onEdit || onDelete || onCopyLink || onStatus) && (
            <div
              className={
                projectComment
                  ? "flex flex-wrap items-center gap-2"
                  : "flex shrink-0 items-center gap-2 mr-0.5"
              }
            >
              {projectComment && onReply && (
                <button
                  type="button"
                  onClick={(event) => {
                    event.stopPropagation();
                    onReply?.();
                  }}
                >
                  Reply
                </button>
              )}
              {onStatus && (
                <button
                  type="button"
                  onClick={(e) => {
                    e.stopPropagation();
                    onStatus();
                  }}
                >
                  {c.status === "draft" ? "Resolve" : "Reopen"}
                </button>
              )}
              {onEdit && (
                <button
                  type="button"
                  aria-label={projectComment ? "Edit comment" : undefined}
                  className="cursor-pointer text-sm text-muted-foreground transition-colors hover:text-foreground"
                  onClick={(e) => {
                    e.stopPropagation();
                    startEdit();
                    setTimeout(() => textareaRef.current?.focus(), 0);
                  }}
                >
                  Edit
                </button>
              )}
              {onDelete && (
                <button
                  type="button"
                  className="cursor-pointer text-sm text-muted-foreground transition-colors hover:text-destructive"
                  aria-label={projectComment ? "Delete comment" : undefined}
                  onClick={(e) => {
                    e.stopPropagation();
                    onDelete();
                  }}
                >
                  Delete
                </button>
              )}
              {onCopyLink && (
                <button
                  type="button"
                  aria-label="Copy link to comment"
                  className="cursor-pointer text-sm text-muted-foreground transition-colors hover:text-foreground"
                  onClick={(e) => {
                    e.stopPropagation();
                    onCopyLink();
                    setLinkCopied(true);
                    window.clearTimeout(linkCopiedTimerRef.current);
                    linkCopiedTimerRef.current = window.setTimeout(
                      () => setLinkCopied(false),
                      2000,
                    );
                  }}
                >
                  {linkCopied ? <CheckIcon className="size-3" /> : <Link2Icon className="size-3" />}
                </button>
              )}
            </div>
          )}
        </div>
      )}
    </div>
  );
}

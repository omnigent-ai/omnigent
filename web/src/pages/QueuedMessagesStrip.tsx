import {
  closestCenter,
  DndContext,
  type CollisionDetection,
  type DragEndEvent,
  KeyboardSensor,
  type Modifier,
  MouseSensor,
  pointerWithin,
  TouchSensor,
  useDraggable,
  useDroppable,
  useSensor,
  useSensors,
} from "@dnd-kit/core";
import {
  ArrowUpIcon,
  ClockIcon,
  GripVerticalIcon,
  ImageIcon,
  PaperclipIcon,
  PencilIcon,
  XIcon,
  ZapIcon,
} from "lucide-react";

import { ARROW_UP_KEY, KeyboardShortcutTooltip } from "@/components/KeyboardShortcut";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Tooltip, TooltipContent, TooltipTrigger } from "@/components/ui/tooltip";
import { isRateLimitHeld, isRateLimitRefused, type QueuedMessage } from "@/store/chatStore";
import { attachmentFilename } from "@/lib/attachments";
import { cn } from "@/lib/utils";

/** Keep touch targets large without enlarging the visible glyphs. */
const ACTION_BUTTON_CLASS =
  "shrink-0 text-muted-foreground transition-colors hover:text-foreground focus-visible:text-foreground max-md:size-11";

const ACTION_ICON_CLASS = "size-3.5 max-md:size-4";

/**
 * Keep the dragged row vertical and inside the scrolling list, which would
 * otherwise clip it. A fixed-position overlay is avoided on purpose: Mobile
 * Safari draws it offset from the finger once the page has shifted for the
 * keyboard.
 */
export const restrictToQueuedList: Modifier = ({
  transform,
  draggingNodeRect,
  scrollableAncestorRects,
}) => {
  const list = scrollableAncestorRects[0];
  if (!draggingNodeRect || !list) return { ...transform, x: 0 };
  const y = Math.min(
    Math.max(transform.y, list.top - draggingNodeRect.top),
    list.bottom - draggingNodeRect.bottom,
  );
  return { ...transform, x: 0, y };
};

export const queuedMessageCollisionDetection: CollisionDetection = (args) =>
  args.pointerCoordinates ? pointerWithin(args) : closestCenter(args);

interface QueuedMessagesStripProps {
  /** Messages waiting to be flushed, in FIFO order (head first). */
  messages: QueuedMessage[];
  /** Remove a queued message by id (per-row delete). */
  onDelete: (queueId: string) => void;
  /** Pull a queued message back into the composer for editing. */
  onEdit: (queueId: string) => void;
  /**
   * Send a queued message now (steer), instead of waiting for the idle flush.
   * Omitted when the session can't steer mid-turn (e.g. native terminals),
   * in which case no steer button is shown.
   */
  onSteer?: (queueId: string) => void;
  /**
   * Stop the running turn and send this message first; pass only while a turn runs.
   * A row that needs its Retry uses that instead.
   */
  onInterruptAndSend?: (queueId: string) => void;
  /** An interrupt is already on its way, so Interrupt and send can't stop anything more. */
  interruptPending?: boolean;
  /**
   * Move `queueId` so it sits before `beforeQueueId` (or to the end when null).
   * Drives drag-to-reorder; omit to render a non-reorderable strip.
   */
  onReorder?: (queueId: string, beforeQueueId: string | null) => void;
  /**
   * The row an empty composer's ↑ recalls (the queue tail). Its edit button
   * shows the ↑ hint; omit when the composer holds text, since ↑ then edits nothing.
   */
  arrowUpRecallQueueId?: string;
  /**
   * Layout class aligning the strip with the composer surface it docks
   * onto (its tuck only hides behind a surface at least as wide, so match
   * that surface's width — e.g. the workspace bar's inset).
   */
  widthClassName?: string;
}

/** When a message the server rate limited sends again on its own, or `null` when it isn't held. */
function rateLimitResendAt(message: QueuedMessage): number | null {
  return message.rateLimit?.resendAt ?? null;
}

/**
 * Whether another of the messages was refused by a rate limit before `message`
 * (the store's own rule: one never refused yields to any refused message), so
 * `message` can't be sent ahead of it.
 */
function refusedEarlier(messages: QueuedMessage[], message: QueuedMessage): boolean {
  const order = message.rateLimit?.order;
  return messages.some(
    (m) =>
      m !== message && isRateLimitRefused(m) && (order === undefined || m.rateLimit!.order < order),
  );
}

/** A single queued-message row, draggable by its grip when reordering is on. */
function QueuedRow({
  message,
  onDelete,
  onEdit,
  onSteer,
  onInterruptAndSend,
  interruptPending,
  steerBlocked,
  reorderable,
  recallsOnArrowUp,
}: {
  message: QueuedMessage;
  onDelete: (queueId: string) => void;
  onEdit: (queueId: string) => void;
  onSteer?: (queueId: string) => void;
  onInterruptAndSend?: (queueId: string) => void;
  interruptPending: boolean;
  /** The conversation waits for its host or out a rate limit, so nothing can be sent now. */
  steerBlocked: boolean;
  reorderable: boolean;
  /** Whether an empty composer's ↑ edits this row. */
  recallsOnArrowUp: boolean;
}) {
  // The whole row drags (via its grip) and is the drop target, so the row
  // follows the finger and dropping anywhere on another row reorders.
  const {
    attributes,
    listeners,
    setNodeRef: setDragRef,
    setActivatorNodeRef,
    transform,
    isDragging,
  } = useDraggable({
    id: message.queueId,
    disabled: !reorderable,
  });
  const { setNodeRef: setDropRef, isOver } = useDroppable({
    id: message.queueId,
    disabled: !reorderable,
  });
  const setRowRef = (node: HTMLDivElement | null) => {
    setDragRef(node);
    setDropRef(node);
  };
  const hasText = message.text.trim().length > 0;
  const files = message.files ?? [];
  const attachmentNames = files.map(attachmentFilename);
  const AttachmentIcon = files.every((file) => file.type.startsWith("image/"))
    ? ImageIcon
    : PaperclipIcon;

  return (
    <div
      ref={setRowRef}
      role="listitem"
      style={transform ? { transform: `translate3d(0, ${transform.y}px, 0)` } : undefined}
      className={cn(
        // WebKit's long-press text selection and callout cancel the touch
        // gesture dnd-kit's TouchSensor relies on, so suppress them on the row.
        "relative flex min-w-0 items-center gap-1 py-0.5 text-sm text-foreground select-none [-webkit-touch-callout:none]",
        isDragging && "z-10 rounded-md bg-background shadow-md ring-1 ring-border ring-inset",
        isOver &&
          !isDragging &&
          "after:absolute after:inset-x-0 after:-bottom-0.5 after:h-0.5 after:rounded-full after:bg-muted-foreground/60",
      )}
    >
      {reorderable ? (
        <Button
          ref={setActivatorNodeRef}
          type="button"
          variant="ghost"
          size="icon-xs"
          aria-label="Reorder queued message"
          className={cn(ACTION_BUTTON_CLASS, "cursor-grab touch-none active:cursor-grabbing")}
          {...attributes}
          {...listeners}
        >
          <GripVerticalIcon className={ACTION_ICON_CLASS} aria-hidden="true" />
        </Button>
      ) : (
        <ClockIcon
          className={cn(ACTION_ICON_CLASS, "mx-1 shrink-0 text-muted-foreground")}
          aria-hidden="true"
        />
      )}
      <div className="flex min-w-0 flex-1 items-center gap-2 max-md:flex-col max-md:items-start max-md:gap-0.5">
        {hasText && (
          <span className="min-w-0 max-w-full truncate" title={message.text}>
            {message.text}
          </span>
        )}
        {attachmentNames.length > 0 && (
          <Badge
            variant="outline"
            data-testid="queued-message-attachments"
            title={attachmentNames.join("\n")}
            className={cn(
              "min-w-0 max-w-[min(16rem,100%)] gap-1.5 rounded-md border-border/60 bg-background/50 px-1.5 font-normal text-muted-foreground transition-none max-sm:gap-1 max-sm:px-1",
              hasText && "md:max-w-[min(14rem,55%)]",
            )}
          >
            <AttachmentIcon
              className={cn("shrink-0", attachmentNames.length > 1 && "max-sm:hidden")}
              aria-hidden="true"
            />
            <span className="min-w-6 truncate">{attachmentNames[0]}</span>
            {attachmentNames.length > 1 && (
              <>
                <span
                  className="shrink-0 border-l border-border/60 pl-1.5 tabular-nums max-sm:border-0 max-sm:pl-0"
                  aria-hidden="true"
                >
                  +{attachmentNames.length - 1}
                </span>
                <span className="sr-only">, {attachmentNames.slice(1).join(", ")}</span>
              </>
            )}
          </Badge>
        )}
      </div>
      {message.requiresRetry && (
        <span className="shrink-0 text-xs text-destructive">Send failed</span>
      )}
      {message.waitingForHost && !message.requiresRetry && (
        <span className="shrink-0 text-xs text-muted-foreground">
          {message.sandboxStartDeadline !== undefined ? "Waiting for sandbox" : "Waiting for host"}
        </span>
      )}
      {/* Always visible (not hover-gated) so the actions are discoverable;
          they brighten on hover/focus. */}
      <span className="flex shrink-0 items-center gap-0">
        <KeyboardShortcutTooltip
          label="Edit queued message"
          keys={recallsOnArrowUp ? [ARROW_UP_KEY] : undefined}
        >
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label="Edit queued message"
            className={ACTION_BUTTON_CLASS}
            onClick={() => onEdit(message.queueId)}
          >
            <PencilIcon className={ACTION_ICON_CLASS} aria-hidden="true" />
          </Button>
        </KeyboardShortcutTooltip>
        {onSteer ? (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                aria-label={
                  message.requiresRetry ? "Retry queued message" : "Send queued message now"
                }
                className={ACTION_BUTTON_CLASS}
                disabled={steerBlocked}
                onClick={() => onSteer(message.queueId)}
              >
                <ArrowUpIcon className="size-4 max-md:size-4" aria-hidden="true" />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="top">
              {message.requiresRetry ? "Retry" : "Send now"}
            </TooltipContent>
          </Tooltip>
        ) : null}
        {onInterruptAndSend ? (
          <Tooltip>
            <TooltipTrigger asChild>
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                aria-label="Interrupt and send queued message"
                className={ACTION_BUTTON_CLASS}
                disabled={steerBlocked || interruptPending || message.requiresRetry === true}
                onClick={() => onInterruptAndSend(message.queueId)}
              >
                <ZapIcon className={ACTION_ICON_CLASS} aria-hidden="true" />
              </Button>
            </TooltipTrigger>
            <TooltipContent side="top">Interrupt and send</TooltipContent>
          </Tooltip>
        ) : null}
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          aria-label="Remove queued message"
          className={ACTION_BUTTON_CLASS}
          onClick={() => onDelete(message.queueId)}
        >
          <XIcon className="size-4 max-md:size-4" aria-hidden="true" />
        </Button>
      </span>
    </div>
  );
}

/**
 * Docked strip above the composer listing messages queued while the agent is
 * busy. Peeks above the composer stack's top surface (`-mb-4` + bottom
 * padding tuck its square bottom corners behind it), mirroring
 * `SubagentComposerTray`. Renders nothing when the queue is empty.
 *
 * Each row can be steered (sent now), sent after interrupting the running turn,
 * edited (pulled back into the composer), deleted, or — when `onReorder` is provided — dragged by its grip to reorder
 * the queue (drains FIFO, so order is the send order).
 */
export function QueuedMessagesStrip({
  messages,
  onDelete,
  onEdit,
  onSteer,
  onInterruptAndSend,
  interruptPending = false,
  onReorder,
  arrowUpRecallQueueId,
  widthClassName,
}: QueuedMessagesStripProps) {
  // Pointer sensors use activation constraints so pressing the grip does not
  // accidentally start a drag. KeyboardSensor keeps reordering operable
  // without a mouse or touch input.
  const sensors = useSensors(
    useSensor(MouseSensor, { activationConstraint: { distance: 5 } }),
    useSensor(TouchSensor, { activationConstraint: { delay: 250, tolerance: 8 } }),
    useSensor(KeyboardSensor),
  );

  // A send a rate limit refused stays in the transcript, as a pending message, until it goes.
  const shown = messages.filter((m) => !isRateLimitHeld(m, messages));
  if (shown.length === 0) return null;

  const handleDragEnd = (event: DragEndEvent) => {
    const { active, over } = event;
    if (onReorder === undefined || over === null || active.id === over.id) return;
    const from = shown.findIndex((m) => m.queueId === active.id);
    const to = shown.findIndex((m) => m.queueId === over.id);
    if (from === -1 || to === -1) return;
    // Dragging down past the target lands after it (before the next row, or the
    // end); dragging up lands before it. Mirrors dnd-kit sortable's semantics
    // and lets a drag reach the very end of the list.
    const beforeQueueId = from < to ? (shown[to + 1]?.queueId ?? null) : shown[to]!.queueId;
    onReorder(String(active.id), beforeQueueId);
  };

  const steerBlocked = messages.some((m) => m.waitingForHost || rateLimitResendAt(m) !== null);
  const rows = shown.map((message) => (
    <QueuedRow
      key={message.queueId}
      message={message}
      onDelete={onDelete}
      onEdit={onEdit}
      onSteer={onSteer}
      onInterruptAndSend={onInterruptAndSend}
      interruptPending={interruptPending}
      // Nothing is sent past a message a rate limit refused earlier; its own Retry still works.
      steerBlocked={steerBlocked || refusedEarlier(messages, message)}
      reorderable={onReorder !== undefined}
      recallsOnArrowUp={message.queueId === arrowUpRecallQueueId}
    />
  ));

  // Desktop shares the card's content inset (COMPOSER_CONTENT_INSET_CLASS);
  // the literal md:px-3 repeats it because the token has no responsive
  // variant. Narrow phones keep the compact px-2.
  return (
    <div
      data-testid="composer-queued-strip"
      className={cn(
        "composer-queued-surface mx-auto -mb-4 flex w-full flex-col rounded-t-2xl px-2 pt-1.5 pb-5.5 md:px-3",
        widthClassName,
      )}
    >
      {/* Cap the list height and scroll when the queue is long, so a big
          backlog never pushes the composer off-screen. ~5 rows tall. */}
      <div
        role="list"
        aria-label="Queued messages"
        className="flex max-h-32 flex-col gap-1 overflow-y-auto overscroll-contain"
      >
        {onReorder === undefined ? (
          rows
        ) : (
          <DndContext
            sensors={sensors}
            collisionDetection={queuedMessageCollisionDetection}
            modifiers={[restrictToQueuedList]}
            onDragEnd={handleDragEnd}
          >
            {rows}
          </DndContext>
        )}
      </div>
    </div>
  );
}

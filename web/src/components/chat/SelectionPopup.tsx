import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { CornerUpLeftIcon, MessageSquarePlusIcon, MessagesSquareIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useTouchClient } from "@/hooks/useTouchClient";
import { getEmbedRoot } from "@/lib/host";

export function SelectionPopup({
  containerRef,
  onReply,
  onAskInSideChat,
}: {
  containerRef: React.RefObject<HTMLElement | null>;
  onReply: (text: string) => void;
  // Present only when the session's harness supports side chat; renders the
  // "Ask in side chat" action beside Reply.
  onAskInSideChat?: (text: string) => void;
}) {
  const [popupPos, setPopupPos] = useState<{ x: number; top: number; bottom: number } | null>(null);
  const touchClient = useTouchClient();
  const selectedTextRef = useRef<string>("");

  const updatePopup = useCallback(() => {
    const sel = window.getSelection();
    if (!sel || sel.isCollapsed || sel.rangeCount === 0) {
      setPopupPos(null);
      selectedTextRef.current = "";
      return;
    }

    const text = sel.toString().trim();
    if (!text) {
      setPopupPos(null);
      selectedTextRef.current = "";
      return;
    }

    // Scope to the conversation container — ignore selections in the composer.
    const container = containerRef.current;
    if (!container) {
      setPopupPos(null);
      selectedTextRef.current = "";
      return;
    }
    const anchor = sel.anchorNode;
    if (!anchor || !container.contains(anchor)) {
      setPopupPos(null);
      selectedTextRef.current = "";
      return;
    }

    const range = sel.getRangeAt(0);
    const rect = range.getBoundingClientRect();
    setPopupPos({
      x: rect.left + rect.width / 2,
      top: rect.top,
      bottom: rect.bottom,
    });
    selectedTextRef.current = text;
  }, [containerRef]);

  useEffect(() => {
    document.addEventListener("mouseup", updatePopup);
    document.addEventListener("selectionchange", updatePopup);
    return () => {
      document.removeEventListener("mouseup", updatePopup);
      document.removeEventListener("selectionchange", updatePopup);
    };
  }, [updatePopup]);

  if (!popupPos) return null;

  const act = (handler: (text: string) => void) => {
    const text = selectedTextRef.current;
    if (!text) return;
    handler(text);
    window.getSelection()?.removeAllRanges();
    setPopupPos(null);
    selectedTextRef.current = "";
  };
  return (
    // A touch browser shows its own selection menu above the selection, so the buttons go below.
    <SelectionPopupActions
      position={{ x: popupPos.x, y: touchClient ? popupPos.bottom : popupPos.top }}
      placement={touchClient ? "below" : "above"}
      onReply={() => act(onReply)}
      onAskInSideChat={onAskInSideChat ? () => act(onAskInSideChat) : undefined}
    />
  );
}

// Override shared-variant translucent hover — these buttons float over text.
const FLOATING_BUTTON_CLASS =
  "mobile-touch-target gap-1 mobile-app:px-3.5 shadow-md hover:bg-secondary hover:brightness-95 dark:hover:brightness-110";

// Clears the handle a touch browser hangs below the end of the selection.
const BELOW_SELECTION_OFFSET_PX = 28;

// Smallest gap left between the buttons and a side of the viewport.
const VIEWPORT_MARGIN_PX = 8;

// Prevent the mousedown from clearing the selection before it is read.
function keepSelection(event: React.MouseEvent) {
  event.preventDefault();
}

/**
 * The popup's buttons on their own, for a selection tracked elsewhere, such as text selected
 * inside a sandboxed space frame. `position` is the selection's top center in viewport
 * coordinates, or its bottom center when `placement` is "below".
 */
export function SelectionPopupActions({
  position,
  placement = "above",
  onReply,
  onAskInSideChat,
  onAddComment,
  note,
}: {
  position: { x: number; y: number };
  placement?: "above" | "below";
  onReply: () => void;
  onAskInSideChat?: () => void;
  /** Comments on the selection, like a file's Add comment. */
  onAddComment?: () => void;
  /** A line under the actions, for example that the selection was shortened. */
  note?: string;
}) {
  const popupRef = useRef<HTMLDivElement>(null);
  // `position.x`, moved inward where the buttons would cross a side of the viewport.
  const [left, setLeft] = useState(position.x);
  useLayoutEffect(() => {
    const reach = (popupRef.current?.offsetWidth ?? 0) / 2 + VIEWPORT_MARGIN_PX;
    setLeft(Math.max(reach, Math.min(position.x, window.innerWidth - reach)));
  }, [position.x, note]);

  // Panel containment changes the fixed-position origin; use the viewport.
  return createPortal(
    <div
      ref={popupRef}
      className="flex w-max flex-wrap justify-center mobile-app:gap-2"
      style={{
        position: "fixed",
        // Translate left by 50% to center the buttons over the midpoint of the
        // selection, and up by 100% + 6px to sit just above the selection rect,
        // or down to sit below it.
        left,
        top: position.y,
        transform:
          placement === "below"
            ? `translate(-50%, ${BELOW_SELECTION_OFFSET_PX}px)`
            : "translate(-50%, calc(-100% - 6px))",
        maxWidth: `calc(100vw - ${2 * VIEWPORT_MARGIN_PX}px)`,
        zIndex: 50,
      }}
    >
      <Button
        type="button"
        variant="secondary"
        size="sm"
        className={FLOATING_BUTTON_CLASS}
        onMouseDown={keepSelection}
        onClick={onReply}
      >
        <CornerUpLeftIcon className="size-3.5" />
        Reply
      </Button>
      {onAskInSideChat ? (
        <Button
          type="button"
          variant="secondary"
          size="sm"
          className={FLOATING_BUTTON_CLASS}
          onMouseDown={keepSelection}
          onClick={onAskInSideChat}
        >
          <MessagesSquareIcon className="size-3.5" />
          Ask in side chat
        </Button>
      ) : null}
      {onAddComment ? (
        <Button
          type="button"
          variant="secondary"
          size="sm"
          className={FLOATING_BUTTON_CLASS}
          onMouseDown={keepSelection}
          onClick={onAddComment}
        >
          <MessageSquarePlusIcon className="size-3.5" />
          Add comment
        </Button>
      ) : null}
      {note ? (
        <p className="mt-1 basis-full rounded-md bg-popover px-2 py-1 text-xs text-muted-foreground shadow-md">
          {note}
        </p>
      ) : null}
    </div>,
    getEmbedRoot() ?? document.body,
  );
}

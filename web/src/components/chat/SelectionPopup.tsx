import { useCallback, useEffect, useLayoutEffect, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { CornerUpLeftIcon, MessageSquarePlusIcon, MessagesSquareIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useTouchClient } from "@/hooks/useTouchClient";
import { getEmbedRoot } from "@/lib/host";
import { getIOSKeyboardViewportHeight, onNativeKeyboardViewportChanged } from "@/lib/nativeBridge";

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

  // Scrolling a selection or opening the keyboard can change which side has room.
  const trackViewport = touchClient && popupPos !== null;
  useEffect(() => {
    if (!trackViewport) return;
    const viewport = window.visualViewport;
    document.addEventListener("scroll", updatePopup, true);
    window.addEventListener("resize", updatePopup);
    viewport?.addEventListener("resize", updatePopup);
    viewport?.addEventListener("scroll", updatePopup);
    const unsubscribeNative = onNativeKeyboardViewportChanged(updatePopup);
    return () => {
      unsubscribeNative();
      document.removeEventListener("scroll", updatePopup, true);
      window.removeEventListener("resize", updatePopup);
      viewport?.removeEventListener("resize", updatePopup);
      viewport?.removeEventListener("scroll", updatePopup);
    };
  }, [trackViewport, updatePopup]);

  if (!popupPos) return null;
  if (touchClient) {
    const { start, end } = visibleViewport();
    if (popupPos.bottom < start || popupPos.top > end) return null;
  }

  const act = (handler: (text: string) => void) => {
    const text = selectedTextRef.current;
    if (!text) return;
    handler(text);
    window.getSelection()?.removeAllRanges();
    setPopupPos(null);
    selectedTextRef.current = "";
  };
  return (
    <SelectionPopupActions
      position={{ x: popupPos.x, y: popupPos.top }}
      touchSelectionBottom={touchClient ? popupPos.bottom : undefined}
      onReply={() => act(onReply)}
      onAskInSideChat={onAskInSideChat ? () => act(onAskInSideChat) : undefined}
    />
  );
}

// Override shared-variant translucent hover — these buttons float over text.
const FLOATING_BUTTON_CLASS =
  "mobile-touch-target gap-1 mobile-app:px-3.5 shadow-md hover:bg-secondary hover:brightness-95 dark:hover:brightness-110";

const VIEWPORT_MARGIN_PX = 8;

// iOS can put its menu on either side. The handle and menu take about 60 CSS pixels
// together, and the browser doesn't expose their bounds.
const TOUCH_MENU_CLEARANCE_PX = 68;

// The iOS shell sizes the app by the native keyboard viewport, which stays taller than
// WebKit's with floating iPad keyboard controls.
function visibleViewport() {
  const viewport = window.visualViewport;
  const start = viewport?.offsetTop ?? 0;
  const height = getIOSKeyboardViewportHeight() ?? viewport?.height ?? window.innerHeight;
  return { start, end: start + height };
}

function touchPopupTop(top: number, bottom: number, height: number) {
  const { start, end } = visibleViewport();
  const spaceAbove = top - start;
  const spaceBelow = end - bottom;
  const required = TOUCH_MENU_CLEARANCE_PX + height + VIEWPORT_MARGIN_PX;
  if (Math.max(spaceAbove, spaceBelow) < required) {
    // A long selection can span the viewport. Stay between its two handles.
    return (start + end - height) / 2;
  }

  // The native menu often opens on the side with more room.
  return spaceAbove > spaceBelow
    ? top - TOUCH_MENU_CLEARANCE_PX - height
    : bottom + TOUCH_MENU_CLEARANCE_PX;
}

// Prevent the mousedown from clearing the selection before it is read.
function keepSelection(event: React.MouseEvent) {
  event.preventDefault();
}

/**
 * The popup's buttons on their own, for a selection tracked elsewhere, such as text selected
 * inside a sandboxed space frame. `position` is the selection's top center in viewport
 * coordinates. Touch selections also pass their bottom edge to allow placement below.
 */
export function SelectionPopupActions({
  position,
  touchSelectionBottom,
  onReply,
  onAskInSideChat,
  onAddComment,
  note,
}: {
  position: { x: number; y: number };
  touchSelectionBottom?: number;
  onReply: () => void;
  onAskInSideChat?: () => void;
  /** Comments on the selection, like a file's Add comment. */
  onAddComment?: () => void;
  /** A line under the actions, for example that the selection was shortened. */
  note?: string;
}) {
  const popupRef = useRef<HTMLDivElement>(null);
  const [left, setLeft] = useState(position.x);
  const [touchTop, setTouchTop] = useState(position.y);
  useLayoutEffect(() => {
    const popup = popupRef.current;
    if (!popup) return;
    const reach = popup.offsetWidth / 2 + VIEWPORT_MARGIN_PX;
    setLeft(Math.max(reach, Math.min(position.x, window.innerWidth - reach)));
    if (touchSelectionBottom !== undefined) {
      setTouchTop(touchPopupTop(position.y, touchSelectionBottom, popup.offsetHeight));
    }
  }, [position, touchSelectionBottom, note]);

  // Panel containment changes the fixed-position origin; use the viewport.
  return createPortal(
    <div
      ref={popupRef}
      className="flex w-max flex-wrap justify-center mobile-app:gap-2"
      style={{
        position: "fixed",
        left,
        top: touchSelectionBottom === undefined ? position.y : touchTop,
        transform:
          touchSelectionBottom === undefined
            ? "translate(-50%, calc(-100% - 6px))"
            : "translateX(-50%)",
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

import { useCallback, useEffect, useLayoutEffect, useRef, useState, type RefObject } from "react";
import { Minimize2Icon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useConversationEntryState } from "@/hooks/useConversationEntryState";
import { useIOSNativeKeyboardInset } from "@/hooks/useIOSNativeKeyboardInset";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import {
  closeGadgetComposerDock,
  gadgetComposerPosition,
  gadgetDraftLabel,
  reopenGadgetComposerDock,
  useSessionDraftSummary,
  resetGadgetComposerDock,
  setGadgetComposerDockElement,
  useGadgetComposerDock,
} from "@/lib/gadgetComposerDock";
import { exitGadgetRailFullScreen, useGadgetRailRequest } from "@/lib/gadgetRailTabs";
import { cn } from "@/lib/utils";

const WIDTH = 576;

// How many frames of each session and gadget pair are mounted, for closing on navigation.
const mountedFrames = new Map<string, number>();

// Menus and dialogs the composer opens render outside the popover; a click there stays in it.
const COMPOSER_LAYERS =
  '[data-radix-popper-content-wrapper], [role="menu"], [role="listbox"], [role="dialog"]';

/**
 * The session's composer over the gadget filling the screen beside `sessionId`, next to the
 * selection Reply quoted (a sheet along the bottom on a phone). The session page renders its own
 * composer into it, so this holds only the frame: Escape, a click elsewhere, or going back into
 * the gadget closes it, keeping the draft, and its button leaves full screen.
 */
export function GadgetComposerPopover({
  gadgetId,
  sessionId,
  areaRef,
}: {
  gadgetId: string;
  sessionId: string;
  /** The gadget's area, which the popover stays inside. */
  areaRef: RefObject<HTMLElement | null>;
}) {
  const fullScreen = useGadgetRailRequest((state) => state.fullScreenGadgetId === gadgetId);
  const ours = useGadgetComposerDock(
    (state) => state.sessionId === sessionId && state.gadgetId === gadgetId,
  );
  const open = useGadgetComposerDock((state) => state.open);
  // Leaving full screen any way forgets the dock; the composer goes back to the session page.
  // Only a real exit counts: opened from the gadget's page, the dock waits while the session's
  // panel first shows the gadget full screen.
  const wasFullScreen = useRef(fullScreen);
  useEffect(() => {
    if (ours && wasFullScreen.current && !fullScreen) resetGadgetComposerDock();
    wasFullScreen.current = fullScreen;
  }, [ours, fullScreen]);
  // Leaving the page while it's open (navigation) closes it, keeping where it was for the badge.
  // It waits a tick, so a remount of the same frame (React's development double mount) keeps it.
  useEffect(() => {
    const key = `${sessionId}\n${gadgetId}`;
    mountedFrames.set(key, (mountedFrames.get(key) ?? 0) + 1);
    return () => {
      mountedFrames.set(key, (mountedFrames.get(key) ?? 1) - 1);
      window.setTimeout(() => {
        if ((mountedFrames.get(key) ?? 0) > 0) return;
        mountedFrames.delete(key);
        const dock = useGadgetComposerDock.getState();
        if (dock.sessionId === sessionId && dock.gadgetId === gadgetId) closeGadgetComposerDock();
      }, 0);
    };
  }, [sessionId, gadgetId]);
  if (!ours || !open || !fullScreen) return null;
  return <PopoverFrame sessionId={sessionId} areaRef={areaRef} />;
}

function PopoverFrame({
  sessionId,
  areaRef,
}: {
  sessionId: string;
  areaRef: RefObject<HTMLElement | null>;
}) {
  const anchor = useGadgetComposerDock((state) => state.anchor);
  const isMobile = useIsMobileViewport();
  // On iOS the docked keyboard covers the bottom of the layout; the sheet sits above it.
  const keyboardInset = useIOSNativeKeyboardInset(isMobile);
  const parked = useConversationEntryState(sessionId).failedUploads.length > 0;
  const frameRef = useRef<HTMLDivElement>(null);
  const [area, setArea] = useState({ width: 0, height: 0 });
  const [size, setSize] = useState({ width: WIDTH, height: 0 });

  // The composer renders into the body through a portal from the session page.
  const bodyRef = useCallback((element: HTMLDivElement | null) => {
    setGadgetComposerDockElement(element);
  }, []);

  useLayoutEffect(() => {
    const areaElement = areaRef.current;
    const frame = frameRef.current;
    if (!areaElement || !frame) return undefined;
    const measure = () => {
      setArea({ width: areaElement.clientWidth, height: areaElement.clientHeight });
      setSize({ width: frame.offsetWidth, height: frame.offsetHeight });
    };
    measure();
    if (typeof ResizeObserver === "undefined") return undefined;
    const observer = new ResizeObserver(measure);
    observer.observe(areaElement);
    observer.observe(frame);
    return () => observer.disconnect();
  }, [areaRef]);

  useEffect(() => {
    const closeOutside = (event: PointerEvent) => {
      const clicked = event.target;
      if (clicked instanceof Node && frameRef.current?.contains(clicked)) return;
      if (clicked instanceof Element && clicked.closest(COMPOSER_LAYERS)) return;
      closeGadgetComposerDock();
    };
    const closeOnFrameFocus = () => {
      // The window blurs when focus moves into the gadget's frame.
      window.setTimeout(() => {
        if (document.activeElement?.tagName === "IFRAME") closeGadgetComposerDock();
      }, 0);
    };
    document.addEventListener("pointerdown", closeOutside, true);
    window.addEventListener("blur", closeOnFrameFocus);
    return () => {
      document.removeEventListener("pointerdown", closeOutside, true);
      window.removeEventListener("blur", closeOnFrameFocus);
    };
  }, []);

  const position = gadgetComposerPosition(area, anchor, size);
  return (
    <div
      ref={frameRef}
      role="dialog"
      aria-label="Reply"
      data-testid="gadget-composer-popover"
      onKeyDown={(event) => {
        // The composer closes it on Escape itself; this covers the popover's own buttons.
        if (event.key !== "Escape" || event.defaultPrevented) return;
        event.preventDefault();
        closeGadgetComposerDock();
      }}
      style={
        isMobile
          ? keyboardInset > 0
            ? { bottom: keyboardInset }
            : undefined
          : { left: position.left, top: position.top, width: Math.min(WIDTH, area.width - 16) }
      }
      className={cn(
        "z-30 flex flex-col rounded-xl border border-border bg-background shadow-lg",
        isMobile
          ? "fixed inset-x-0 bottom-0 rounded-b-none border-x-0 border-b-0"
          : // No overflow clipping: the composer's slash and "@" menus open above it.
            "absolute",
      )}
    >
      <div className="flex items-center gap-2 px-3 pt-2 text-sm text-muted-foreground">
        <span className="min-w-0 flex-1 truncate">
          {parked ? (
            <span role="alert" className="text-destructive">
              Couldn’t send a message ·{" "}
              <Button
                type="button"
                variant="link"
                size="xs"
                className="h-auto p-0 text-destructive"
                componentId="gadgets.composer_popover.retry_after_exit"
                onClick={() => exitGadgetRailFullScreen(sessionId)}
              >
                Leave full screen to retry
              </Button>
            </span>
          ) : null}
        </span>
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          aria-label="Exit full screen, keeping the draft"
          title="Exit full screen, keeping the draft"
          componentId="gadgets.composer_popover.exit_full_screen"
          onClick={() => exitGadgetRailFullScreen(sessionId)}
        >
          <Minimize2Icon className="size-3.5" />
        </Button>
      </div>
      <div ref={bodyRef} data-testid="gadget-composer-popover-body" />
    </div>
  );
}

/**
 * On the Open session button of a gadget filling the screen, while the session's composer popover
 * is closed: "Couldn't send" when the session holds a parked upload failure, else the session's
 * draft. Clicking it opens the composer again where it last was, with the failure's notice.
 */
export function GadgetDraftBadge({ sessionId }: { sessionId: string }) {
  const gadgetId = useGadgetRailRequest((state) => state.fullScreenGadgetId);
  const open = useGadgetComposerDock(
    (state) => state.open && state.sessionId === sessionId && state.gadgetId === gadgetId,
  );
  const { quotes, any } = useSessionDraftSummary(sessionId);
  const parked = useConversationEntryState(sessionId).failedUploads.length > 0;
  if (gadgetId === null || open || !(parked || any)) return null;
  return (
    <Button
      type="button"
      variant="outline"
      size="xs"
      componentId={
        parked ? "gadgets.composer_popover.reopen_failed" : "gadgets.composer_popover.reopen"
      }
      className={cn(
        "pointer-events-auto rounded-full bg-background",
        parked && "border-destructive text-destructive",
      )}
      onClick={() => reopenGadgetComposerDock(sessionId, gadgetId)}
    >
      {parked ? "Couldn’t send" : gadgetDraftLabel(quotes)}
    </Button>
  );
}

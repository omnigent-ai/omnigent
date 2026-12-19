import {
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
  type ComponentType,
  type CSSProperties,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
  type RefObject,
} from "react";
import { GripHorizontalIcon, Minimize2Icon, XIcon } from "lucide-react";
import { Button } from "@/components/ui/button";
import { useConversationEntryState } from "@/hooks/useConversationEntryState";
import { useIOSNativeKeyboardInset } from "@/hooks/useIOSNativeKeyboardInset";
import { useIsMobileViewport } from "@/hooks/useIsMobileViewport";
import {
  clampSpaceComposerPosition,
  closeSpaceComposerDock,
  moveSpaceComposerDock,
  spaceComposerPosition,
  spaceDraftLabel,
  reopenSpaceComposerDock,
  useSessionDraftSummary,
  resetSpaceComposerDock,
  setSpaceComposerDockElement,
  SPACE_COMPOSER_MARGIN,
  spaceComposerEditorCap,
  spaceComposerScrollBudget,
  type SpaceComposerScrollBudget,
  useSpaceComposerDock,
} from "@/lib/spaceComposerDock";
import { isImeCompositionKeyEvent } from "@/lib/ime";
import { Link } from "@/lib/routing";
import { exitSpaceRailFullScreen, useSpaceRailRequest } from "@/lib/spaceRailTabs";
import { cn } from "@/lib/utils";
import { useSessionControlSlotRef } from "@/shell/MobileHeaderControlsSlot";

const WIDTH = 576;

// How many frames of each session and space pair are mounted, for closing on navigation.
const mountedFrames = new Map<string, number>();

// Controls in the popover's top row: pressing one uses it rather than moving the popover.
const ROW_CONTROLS = 'button, a, input, textarea, select, [role="button"], [contenteditable]';
// How far an arrow key moves the popover, and with Shift.
const KEY_STEP = 16;
const KEY_STEP_LARGE = 64;

// Menus and dialogs the composer opens render outside the popover; a click there stays in it.
const COMPOSER_LAYERS =
  '[data-radix-popper-content-wrapper], [role="menu"], [role="listbox"], [role="dialog"]';

/**
 * The session's composer over the space filling the screen beside `sessionId`, next to the
 * selection Reply quoted (a sheet along the bottom on a phone). The session page renders its own
 * composer into it, so this holds only the frame: Escape, a click elsewhere, or going back into
 * the space closes it, keeping the draft, and its button leaves full screen.
 */
export function SpaceComposerPopover({
  spaceId,
  sessionId,
  areaRef,
}: {
  spaceId: string;
  sessionId: string;
  /** The space's area, which the popover stays inside. */
  areaRef: RefObject<HTMLElement | null>;
}) {
  const fullScreen = useSpaceRailRequest((state) => state.fullScreenSpaceId === spaceId);
  const ours = useSpaceComposerDock(
    (state) => state.sessionId === sessionId && state.spaceId === spaceId,
  );
  const open = useSpaceComposerDock((state) => state.open);
  // Leaving full screen any way forgets the dock; the composer goes back to the session page.
  // Only a real exit counts: opened from the space's page, the dock waits while the session's
  // panel first shows the space full screen.
  const wasFullScreen = useRef(fullScreen);
  useEffect(() => {
    if (ours && wasFullScreen.current && !fullScreen) resetSpaceComposerDock();
    wasFullScreen.current = fullScreen;
  }, [ours, fullScreen]);
  // Leaving the page while it's open (navigation) closes it, keeping where it was for the badge.
  // It waits a tick, so a remount of the same frame (React's development double mount) keeps it.
  useEffect(() => {
    const key = `${sessionId}\n${spaceId}`;
    mountedFrames.set(key, (mountedFrames.get(key) ?? 0) + 1);
    return () => {
      mountedFrames.set(key, (mountedFrames.get(key) ?? 1) - 1);
      window.setTimeout(() => {
        if ((mountedFrames.get(key) ?? 0) > 0) return;
        mountedFrames.delete(key);
        const dock = useSpaceComposerDock.getState();
        if (dock.sessionId === sessionId && dock.spaceId === spaceId) closeSpaceComposerDock();
      }, 0);
    };
  }, [sessionId, spaceId]);
  if (!ours || !open || !fullScreen) return null;
  return <PopoverFrame sessionId={sessionId} areaRef={areaRef} />;
}

/** A session's composer, rendered by a page that shows a space outside any session. */
export type HostedSpaceComposer = ComponentType<{
  sessionId: string;
  /** Called once a message is sent or queued: the popover closes. */
  onSent: () => void;
  /** Told the stable id of each message it sends, so only its own failures reopen the popover. */
  onSubmission: (stableId: string) => void;
}>;

/**
 * The same popover over a space a page shows outside any session (a project's Home): Reply opens
 * it next to the selection, holding `Composer` for the space's session. Escape, a click
 * elsewhere, sending, or leaving the page closes it.
 */
export function HostedSpaceComposerPopover({
  spaceId,
  areaRef,
  Composer,
  active = true,
}: {
  spaceId: string;
  areaRef: RefObject<HTMLElement | null>;
  Composer: HostedSpaceComposer;
  /** Whether the page shows the space; while it doesn't, the popover closes and failures wait. */
  active?: boolean;
}) {
  // The session it last opened for, kept while closed so a failed send can bring it back.
  const dockSession = useSpaceComposerDock((state) =>
    state.spaceId === spaceId ? state.sessionId : null,
  );
  const open = useSpaceComposerDock((state) => state.open && state.spaceId === spaceId);
  // Sending closes the popover before the send settles; a failure of a message it sent opens it
  // again, with a notice. A failed upload waits in the session; a failed text send comes back
  // into the draft. Failures of messages sent elsewhere (the session's own panel) stay there.
  const ownSends = useRef(new Set<string>());
  const onSubmission = useCallback((stableId: string) => {
    ownSends.current.add(stableId);
  }, []);
  const entry = useConversationEntryState(dockSession);
  const ownUploadFailures = entry.failedUploads
    .map((upload) => upload.stableId ?? upload.uploadFailure?.stableId)
    .filter((id): id is string => id !== undefined && ownSends.current.has(id));
  const uploadFailureKey = ownUploadFailures.join(" ");
  const failedSend =
    entry.failedSendDraft?.stableId !== undefined &&
    ownSends.current.has(entry.failedSendDraft.stableId)
      ? entry.failedSendDraft
      : null;
  const restored = entry.restoredSendDraft;
  const known = useRef({ uploadFailureKey, failedSend, restored });
  // The failed send the composer hasn't taken yet, to tell whether it put the text back.
  const awaitedSend = useRef<typeof failedSend>(null);
  const [notice, setNotice] = useState<string | null>(null);
  // A failure while the page was hidden, shown once it is back.
  const [deferred, setDeferred] = useState(false);
  useEffect(() => {
    const before = known.current;
    known.current = { uploadFailureKey, failedSend, restored };
    if (dockSession === null) return;
    const earlier = new Set(before.uploadFailureKey.split(" "));
    let reopen =
      uploadFailureKey !== "" && uploadFailureKey.split(" ").some((id) => !earlier.has(id));
    if (failedSend !== null && before.failedSend === null) {
      awaitedSend.current = failedSend;
      reopen = true;
    }
    const awaited = awaitedSend.current;
    if (entry.failedSendDraft === null && awaited !== null) {
      awaitedSend.current = null;
      const returned =
        restored !== before.restored && restored !== null && restored.stableId === awaited.stableId;
      setNotice(
        returned
          ? "Couldn’t send the message; it’s back in the draft."
          : "Couldn’t send the message.",
      );
    }
    if (!reopen) return;
    if (active) reopenSpaceComposerDock(dockSession, spaceId);
    else setDeferred(true);
  }, [dockSession, uploadFailureKey, failedSend, entry.failedSendDraft, restored, spaceId, active]);
  useEffect(() => {
    if (!active) {
      if (useSpaceComposerDock.getState().spaceId === spaceId) closeSpaceComposerDock();
      return;
    }
    if (!deferred || dockSession === null) return;
    setDeferred(false);
    reopenSpaceComposerDock(dockSession, spaceId);
  }, [active, deferred, dockSession, spaceId]);
  // Kept while the page is hidden, for when it opens again there.
  if (!open && !deferred && notice !== null) setNotice(null);
  // Leaving the page while it's open closes it, after a tick, as the session popover does.
  useEffect(
    () => () => {
      window.setTimeout(() => {
        if (useSpaceComposerDock.getState().spaceId === spaceId) closeSpaceComposerDock();
      }, 0);
    },
    [spaceId],
  );
  if (!open || !active || dockSession === null) return null;
  const sessionId = dockSession;
  return (
    <PopoverFrame
      sessionId={sessionId}
      areaRef={areaRef}
      notice={notice ?? undefined}
      // Its Retry and Remove are in the session's transcript.
      retryAction={
        <Link
          to={`/c/${sessionId}`}
          className="font-medium text-destructive underline-offset-4 hover:underline"
        >
          Open session to retry
        </Link>
      }
      headerAction={
        <Button
          type="button"
          variant="ghost"
          size="icon-xs"
          aria-label="Close, keeping the draft"
          title="Close, keeping the draft"
          componentId="spaces.composer_popover.close_hosted"
          onClick={closeSpaceComposerDock}
        >
          <XIcon className="size-3.5" />
        </Button>
      }
    >
      <Composer sessionId={sessionId} onSent={closeSpaceComposerDock} onSubmission={onSubmission} />
    </PopoverFrame>
  );
}

/** The session composer's own controls, in the phone sheet's header. */
function SheetControls({ sessionId }: { sessionId: string }) {
  const host = useSessionControlSlotRef(sessionId, "host");
  const permission = useSessionControlSlotRef(sessionId, "permission");
  const harness = useSessionControlSlotRef(sessionId, "harness");
  return (
    <div
      data-testid="space-composer-sheet-controls"
      className="flex min-w-0 flex-wrap items-center gap-1 px-3 pt-2 empty:hidden"
    >
      <div ref={host} className="empty:hidden" />
      <div ref={permission} className="empty:hidden" />
      <div ref={harness} className="empty:hidden" />
    </div>
  );
}

function PopoverFrame({
  sessionId,
  areaRef,
  headerAction,
  retryAction,
  notice,
  children,
}: {
  sessionId: string;
  areaRef: RefObject<HTMLElement | null>;
  /** Replaces Leave full screen to retry, for a send that couldn't upload. */
  retryAction?: ReactNode;
  /** A failure to show when no upload is parked. */
  notice?: ReactNode;
  /** Replaces the Exit full screen button, for a space shown outside a session. */
  headerAction?: ReactNode;
  /** The composer to hold; without it, the session page renders its own into the body. */
  children?: ReactNode;
}) {
  const anchor = useSpaceComposerDock((state) => state.anchor);
  const isMobile = useIsMobileViewport();
  // On iOS the docked keyboard covers the bottom of the layout; the sheet sits above it.
  const keyboardInset = useIOSNativeKeyboardInset(isMobile);
  const parked = useConversationEntryState(sessionId).failedUploads.length > 0;
  const frameRef = useRef<HTMLDivElement>(null);
  const composingRef = useRef(false);
  const [area, setArea] = useState({ width: 0, height: 0 });
  const [size, setSize] = useState({ width: WIDTH, height: 0 });
  // Caps for the composer's scrolling regions, so a tall draft keeps Send in view.
  const [budget, setBudget] = useState<(SpaceComposerScrollBudget & { editor: number }) | null>(
    null,
  );

  // The composer renders into the body through a portal from the session page.
  const hosted = children !== undefined;
  const bodyRef = useCallback(
    (element: HTMLDivElement | null) => {
      if (!hosted) setSpaceComposerDockElement(element);
    },
    [hosted],
  );

  useLayoutEffect(() => {
    const areaElement = areaRef.current;
    const frame = frameRef.current;
    if (!areaElement || !frame) return undefined;
    const measure = () => {
      setArea({ width: areaElement.clientWidth, height: areaElement.clientHeight });
      setSize({ width: frame.offsetWidth, height: frame.offsetHeight });
      const input = frame.querySelector<HTMLElement>("[data-composer-input-area]");
      const attachments = frame.querySelector<HTMLElement>("[data-composer-attachments]");
      const editor = input?.querySelector<HTMLElement>("textarea, .cm-scroller") ?? null;
      // The input region's padding and quote cards, around the editor.
      const chrome = input && editor ? input.scrollHeight - editor.offsetHeight : 0;
      const region = (element: HTMLElement | null) => ({
        shown: element?.offsetHeight ?? 0,
        content: element?.scrollHeight ?? 0,
      });
      // The input's content counts the editor's whole text, not its capped height, so applying
      // the caps changes nothing the next time they're measured.
      const inputRegion = editor
        ? { shown: input?.offsetHeight ?? 0, content: chrome + editor.scrollHeight }
        : region(input);
      const caps = spaceComposerScrollBudget(
        areaElement.clientHeight - 2 * SPACE_COMPOSER_MARGIN,
        frame.offsetHeight,
        inputRegion,
        region(attachments),
      );
      const next = { ...caps, editor: spaceComposerEditorCap(caps.input, chrome) };
      setBudget((current) =>
        current?.input === next.input &&
        current.attachments === next.attachments &&
        current.editor === next.editor
          ? current
          : next,
      );
    };
    measure();
    // A capped region's content can grow without the popover changing size: typing, or rows
    // added or removed. Those measure again too.
    frame.addEventListener("input", measure);
    const mutations =
      typeof MutationObserver === "undefined" ? null : new MutationObserver(measure);
    mutations?.observe(frame, { childList: true, subtree: true });
    const observer = typeof ResizeObserver === "undefined" ? null : new ResizeObserver(measure);
    observer?.observe(areaElement);
    observer?.observe(frame);
    return () => {
      frame.removeEventListener("input", measure);
      mutations?.disconnect();
      observer?.disconnect();
    };
  }, [areaRef]);

  useEffect(() => {
    const closeOutside = (event: PointerEvent) => {
      const clicked = event.target;
      if (clicked instanceof Node && frameRef.current?.contains(clicked)) return;
      if (clicked instanceof Element && clicked.closest(COMPOSER_LAYERS)) return;
      closeSpaceComposerDock();
    };
    const closeOnFrameFocus = () => {
      // The window blurs when focus moves into the space's frame.
      window.setTimeout(() => {
        if (document.activeElement?.tagName === "IFRAME") closeSpaceComposerDock();
      }, 0);
    };
    document.addEventListener("pointerdown", closeOutside, true);
    window.addEventListener("blur", closeOnFrameFocus);
    return () => {
      document.removeEventListener("pointerdown", closeOutside, true);
      window.removeEventListener("blur", closeOnFrameFocus);
    };
  }, []);

  // Moved by the viewer, it stays where they put it, kept inside the space as that resizes.
  const moved = useSpaceComposerDock((state) => state.moved);
  const position = moved
    ? clampSpaceComposerPosition(moved, area, size)
    : spaceComposerPosition(area, anchor, size);
  const drag = useRef<{ pointerId: number; x: number; y: number; left: number; top: number }>(null);
  const moveTo = (left: number, top: number) =>
    moveSpaceComposerDock(clampSpaceComposerPosition({ left, top }, area, size));
  const startDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (isMobile || event.button !== 0) return;
    const target = event.target instanceof Element ? event.target : null;
    if (target?.closest(ROW_CONTROLS) && !target.closest("[data-composer-grip]")) return;
    // Keeps the drag from selecting text; the grip still takes focus for its arrow keys.
    event.preventDefault();
    if (target?.closest("[data-composer-grip]")) (target.closest("button") as HTMLElement).focus();
    event.currentTarget.setPointerCapture?.(event.pointerId);
    drag.current = {
      pointerId: event.pointerId,
      x: event.clientX,
      y: event.clientY,
      left: position.left,
      top: position.top,
    };
  };
  const continueDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    const start = drag.current;
    if (start?.pointerId !== event.pointerId) return;
    moveTo(start.left + event.clientX - start.x, start.top + event.clientY - start.y);
  };
  const endDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (drag.current?.pointerId !== event.pointerId) return;
    drag.current = null;
    event.currentTarget.releasePointerCapture?.(event.pointerId);
  };
  const moveByKey = (event: ReactKeyboardEvent<HTMLButtonElement>) => {
    const step = event.shiftKey ? KEY_STEP_LARGE : KEY_STEP;
    const delta: Record<string, [number, number]> = {
      ArrowLeft: [-step, 0],
      ArrowRight: [step, 0],
      ArrowUp: [0, -step],
      ArrowDown: [0, step],
    };
    const by = delta[event.key];
    if (!by) return;
    event.preventDefault();
    moveTo(position.left + by[0], position.top + by[1]);
  };
  return (
    <div
      ref={frameRef}
      role="dialog"
      aria-label="Reply"
      data-testid="space-composer-popover"
      data-composer-budget={!isMobile && budget ? "" : undefined}
      onCompositionStart={() => {
        composingRef.current = true;
      }}
      onCompositionEnd={() => {
        composingRef.current = false;
      }}
      onKeyDown={(event) => {
        // The composer closes it on Escape itself; this covers the popover's own buttons.
        if (event.key !== "Escape" || event.defaultPrevented) return;
        // An Escape that cancels IME composition stays with the input method.
        if (isImeCompositionKeyEvent(event, composingRef.current)) return;
        event.preventDefault();
        closeSpaceComposerDock();
      }}
      style={
        isMobile
          ? keyboardInset > 0
            ? { bottom: keyboardInset }
            : undefined
          : ({
              left: position.left,
              top: position.top,
              width: Math.min(WIDTH, area.width - 16),
              ...(budget && {
                "--composer-input-max-height": `${budget.input}px`,
                "--composer-attachments-max-height": `${budget.attachments}px`,
                "--composer-editor-max-height": `${budget.editor}px`,
              }),
            } as CSSProperties)
      }
      className={cn(
        "z-30 flex flex-col rounded-xl border border-border bg-background shadow-lg",
        isMobile
          ? "fixed inset-x-0 bottom-0 rounded-b-none border-x-0 border-b-0 pb-[var(--omnigent-safe-bottom)]"
          : // No overflow clipping: the composer's slash and "@" menus open above it.
            "absolute",
      )}
    >
      {/* A phone has no Open session menu over the space: the composer's host, permission and
      harness controls show in the sheet instead. */}
      {isMobile && !hosted && <SheetControls sessionId={sessionId} />}
      {/* On a desktop the whole top row moves the popover, so the space under it can be read.
      A double-click puts it back by the selection. */}
      <div
        data-testid="space-composer-drag-handle"
        title={isMobile ? undefined : "Drag to move · double-click puts it back"}
        onPointerDown={startDrag}
        onPointerMove={continueDrag}
        onPointerUp={endDrag}
        onPointerCancel={endDrag}
        onDoubleClick={(event) => {
          if (isMobile) return;
          const target = event.target instanceof Element ? event.target : null;
          if (target?.closest(ROW_CONTROLS) && !target.closest("[data-composer-grip]")) return;
          moveSpaceComposerDock(null);
        }}
        className={cn(
          "flex items-center gap-2 px-3 pt-2 text-sm text-muted-foreground",
          !isMobile && "cursor-grab touch-none select-none active:cursor-grabbing",
        )}
      >
        {/* The row is the handle; this shows only on keyboard focus, for the arrow keys. */}
        {!isMobile && (
          <button
            type="button"
            data-composer-grip
            aria-label="Move the reply box"
            title="Arrow keys move it · double-click puts it back"
            onKeyDown={moveByKey}
            className="sr-only shrink-0 items-center justify-center rounded-sm text-muted-foreground focus-visible:not-sr-only focus-visible:-ml-1 focus-visible:flex focus-visible:h-5 focus-visible:w-6 focus-visible:ring-2 focus-visible:ring-ring/50 focus-visible:outline-none"
          >
            <GripHorizontalIcon aria-hidden className="size-3.5" />
          </button>
        )}
        <span className="min-w-0 flex-1 truncate">
          {parked ? (
            <span role="alert" className="text-destructive">
              Couldn’t send a message ·{" "}
              {retryAction ?? (
                <Button
                  type="button"
                  variant="link"
                  size="xs"
                  className="h-auto p-0 text-destructive"
                  componentId="spaces.composer_popover.retry_after_exit"
                  onClick={() => exitSpaceRailFullScreen(sessionId)}
                >
                  Leave full screen to retry
                </Button>
              )}
            </span>
          ) : notice ? (
            <span role="alert" className="text-destructive">
              {notice}
            </span>
          ) : null}
        </span>
        {headerAction ?? (
          <Button
            type="button"
            variant="ghost"
            size="icon-xs"
            aria-label="Exit full screen, keeping the draft"
            title="Exit full screen, keeping the draft"
            componentId="spaces.composer_popover.exit_full_screen"
            onClick={() => exitSpaceRailFullScreen(sessionId)}
          >
            <Minimize2Icon className="size-3.5" />
          </Button>
        )}
      </div>
      <div ref={bodyRef} data-testid="space-composer-popover-body">
        {children}
      </div>
    </div>
  );
}

/**
 * On the Open session button of a space filling the screen, while the session's composer popover
 * is closed: "Couldn't send" when the session holds a parked upload failure, else the session's
 * draft. Clicking it opens the composer again where it last was, with the failure's notice.
 */
export function SpaceDraftBadge({ sessionId }: { sessionId: string }) {
  const spaceId = useSpaceRailRequest((state) => state.fullScreenSpaceId);
  const open = useSpaceComposerDock(
    (state) => state.open && state.sessionId === sessionId && state.spaceId === spaceId,
  );
  const { quotes, any } = useSessionDraftSummary(sessionId);
  const parked = useConversationEntryState(sessionId).failedUploads.length > 0;
  if (spaceId === null || open || !(parked || any)) return null;
  return (
    <Button
      type="button"
      variant="outline"
      size="xs"
      componentId={
        parked ? "spaces.composer_popover.reopen_failed" : "spaces.composer_popover.reopen"
      }
      className={cn(
        "pointer-events-auto rounded-full bg-background",
        parked && "border-destructive text-destructive",
      )}
      onClick={() => reopenSpaceComposerDock(sessionId, spaceId)}
    >
      {parked ? "Couldn’t send" : spaceDraftLabel(quotes)}
    </Button>
  );
}
